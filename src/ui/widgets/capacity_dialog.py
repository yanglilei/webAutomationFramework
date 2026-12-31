"""Shared editor for the dashboard and common settings."""
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout

from src.frame.services import resource_pool
from src.ui.widgets.desktop_style import CONTROLS, SELECTED, ACCENT, SURFACE, use_theme


def sync_note(connection):
    limits = connection.limits
    state = limits.state
    if limits.problem:
        return limits.problem
    if state.conflict:
        return "两端均有修改，已采用较小值。请核对并保存。"
    if not connection.bound:
        return ""
    if limits.legacy:
        return "当前 CRM 版本不支持双向同步，请升级管理端。"
    if state.pending or state.revision < 0 or not connection.status.text().startswith("已连接"):
        return "本机设置立即生效，连接 CRM 后同步。"
    return "已与 CRM 同步"


class CapacityDialog(QDialog):
    def __init__(self, connection, parent):
        super().__init__(parent)
        self.setWindowTitle("设备容量设置")
        self.setFixedWidth(426)
        self.connection = connection
        self.original = connection.limits.state
        use_theme(self, CONTROLS + f"""
            QDialog {{ background: {SURFACE}; }}
            QFrame#usageCard {{ background: {SELECTED}; border-radius: 8px; }}
            QSpinBox {{ font-size: 18px; color: {ACCENT}; font-weight: 600; padding: 8px 12px; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        label = QLabel("最大同时运行账号数")
        label.setProperty("heading", True)
        layout.addWidget(label)
        self.limit = QSpinBox()
        self.limit.setAccessibleName(label.text())
        self.limit.setRange(1, 100)
        self.limit.setValue(self.original.value)
        self.limit.setButtonSymbols(QSpinBox.NoButtons)
        self.limit.setAlignment(Qt.AlignCenter)
        controls = QHBoxLayout()
        for symbol, description, action in (("−", "减少一个名额", self.limit.stepDown),
                                            ("＋", "增加一个名额", self.limit.stepUp)):
            button = QPushButton(symbol)
            button.setAutoDefault(False)
            button.setAccessibleName(description)
            button.setFixedSize(44, 42)
            button.setAutoRepeat(True)
            button.clicked.connect(action)
            controls.addWidget(button)
        controls.insertWidget(1, self.limit, 1)
        layout.addLayout(controls)
        hint = QLabel("本地与 CRM 共享 1～100 个名额，保存后立即生效。" if connection.bound
                      else "可设 1～100 个名额，重启后仍生效。绑定 CRM 后共享。")
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)
        panel = QFrame()
        panel.setObjectName("usageCard")
        box = QHBoxLayout(panel)
        box.setContentsMargins(14, 12, 14, 12)
        self.counts = []
        for title in ("本地占用", "CRM 占用", "预留"):
            text = QLabel()
            self.counts.append((title, text))
            text.setAlignment(Qt.AlignCenter)
            box.addWidget(text)
        layout.addWidget(panel)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setProperty("tone", "warning")
        layout.addWidget(self.warning)
        self.note = QLabel(sync_note(connection))
        self.note.setWordWrap(True)
        self.note.setProperty("muted", True)
        self.note.setVisible(bool(self.note.text()))
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.save_button = QPushButton("保存")
        self.save_button.setProperty("role", "primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self.save)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)
        self.limit.valueChanged.connect(self.preview)
        timer = QTimer(self)
        timer.timeout.connect(self.refresh_counts)
        timer.start(1000)
        self.refresh_counts()
        self.limit.selectAll()

    def refresh_counts(self):
        remote, _, local, _ = self.connection.occupancy()
        held = resource_pool.usage()["reserved"]
        self.running = len(remote) + max(0, local - held)
        for (title, label), count in zip(self.counts, (max(0, local-held), len(remote), held)):
            label.setText(f"{title}  <b>{count}</b>")
        self.preview(self.limit.value())

    def preview(self, value):
        self.warning.setText(f"已占用 {self.running} 个名额。已有任务继续，空出名额后再启动新账号。")
        self.warning.setVisible(value < self.running)
        self.adjustSize()

    def save(self):
        try:
            self.connection.limits.edit(self.limit.value(), self.original, self.connection.bound)
        except ValueError as exc:
            self.original = self.connection.limits.state
            self.limit.setValue(self.original.value)
            self.note.setText(str(exc))
            self.note.show()
        except OSError:
            self.note.setText("保存失败，请检查本机数据目录的写入权限。")
            self.note.show()
        else:
            self.accept()
