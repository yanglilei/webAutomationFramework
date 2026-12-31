from math import ceil
from typing import List

from PyQt5.QtCore import QSignalBlocker, QSize, Qt
from PyQt5.QtGui import QFont, QFontMetricsF
from PyQt5.QtWidgets import QTabBar

from src.frame.base.ui.base_ui import TabWidgetInfo, BaseTabWidget
from src.ui.widgets.desktop_style import BORDER, CANVAS, MUTED, use_theme
from .batch_cards import PRIMARY
from .ui_execute_task import UIExecuteTask
from .ui_feedback import FeedbackPage
from .ui_task_batch import UITaskBatch


class TaskTabs(QTabBar):
    """Use the same font for Qt's layout and paint stages, reserving the bold label's ink bounds."""

    def __init__(self):
        super().__init__()
        font = self.font()
        font.setPixelSize(16)
        self.setFont(font)
        self.setElideMode(Qt.ElideNone)
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setUsesScrollButtons(True)

    def label_size(self, index):
        text = self.tabText(index)
        width = height = 0
        for weight in (QFont.Normal, QFont.Bold):
            font = self.font()
            font.setWeight(weight)
            metrics = QFontMetricsF(font, self)
            bounds = metrics.boundingRect(text)
            width = max(width, metrics.horizontalAdvance(text), bounds.width())
            height = max(height, metrics.height(), bounds.height())
        return QSize(ceil(width), ceil(height))

    def tabSizeHint(self, index):
        return self.label_size(index) + QSize(24, 22)

    def minimumTabSizeHint(self, index):
        return self.tabSizeHint(index)


class RunningCenterWidget(BaseTabWidget):
    def __init__(self):
        self.tab_execute_task = UIExecuteTask()
        self.feedback_page = FeedbackPage()
        super().__init__()
        # Keep the two existing page stacks and their navigation signals, with one visible tab strip.
        inner = self.tab_execute_task.tab_widget
        self.tabs = TaskTabs()
        self.tabs.setAccessibleName("本地任务视图")
        for name in ("全自动任务", "半自动任务", "定时任务", "执行反馈"):
            self.tabs.addTab(name)
        self.layout().setContentsMargins(0, 0, 0, 0)
        self.layout().setSpacing(0)
        self.layout().insertWidget(0, self.tabs)
        self.tab_execute_task.layout().setContentsMargins(0, 0, 0, 0)
        for stack in (inner, self.tab_widget):
            stack.tabBar().hide()
            use_theme(stack, f"QTabWidget::pane {{ border: 0; background: {CANVAS}; }}")
            stack.currentChanged.connect(self._sync_tabs)
        use_theme(self.tabs, f"""
            QTabBar {{ background: {CANVAS}; border-bottom: 1px solid {BORDER}; }}
            QTabBar::tab {{ color: {MUTED}; background: transparent;
                padding: 6px 4px; border-bottom: 2px solid transparent; }}
            QTabBar::tab:selected {{ color: {PRIMARY}; font-weight: 600; border-bottom-color: {PRIMARY}; }}
            QTabBar::tab:hover {{ color: {PRIMARY}; }}
        """)
        self.tabs.currentChanged.connect(self._switch_tab)
        for table in self.tab_execute_task.findChildren(UITaskBatch):
            table.feedback_requested.connect(self.open_feedback)

    def _switch_tab(self, index):
        if index == self.tabs.count() - 1:
            self.tab_widget.setCurrentWidget(self.feedback_page)
        else:
            self.tab_execute_task.tab_widget.setCurrentIndex(index)
            self.tab_widget.setCurrentWidget(self.tab_execute_task)

    def _sync_tabs(self):
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(self.tabs.count() - 1 if self.tab_widget.currentWidget() is self.feedback_page
                                      else self.tab_execute_task.tab_widget.currentIndex())

    def open_feedback(self, batch):
        self.feedback_page.locate(batch)
        self.tab_widget.setCurrentWidget(self.feedback_page)

    def add_tab_widgets(self) -> List[TabWidgetInfo]:
        return [TabWidgetInfo("执行任务", self.tab_execute_task),
                TabWidgetInfo("执行反馈", self.feedback_page)
                ]

    def has_running_task(self) -> bool:
        return self.tab_execute_task.has_running_task()
