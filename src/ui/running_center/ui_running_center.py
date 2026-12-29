from typing import List

from src.frame.base.ui.base_ui import TabWidgetInfo, BaseTabWidget
from src.ui.running_center.ui_execute_task import UIExecuteTask
from src.ui.widgets.desktop_style import TABS, use_theme


from .ui_feedback import FeedbackPage
from .ui_task_batch import UITaskBatch


class RunningCenterWidget(BaseTabWidget):
    def __init__(self):
        self.tab_execute_task = UIExecuteTask()
        self.feedback_page = FeedbackPage()
        super().__init__()
        use_theme(self.tab_widget, TABS)
        for table in self.tab_execute_task.findChildren(UITaskBatch):
            table.feedback_requested.connect(self.open_feedback)

    def open_feedback(self, batch):
        self.feedback_page.locate(batch)
        self.tab_widget.setCurrentWidget(self.feedback_page)

    def add_tab_widgets(self) -> List[TabWidgetInfo]:
        return [TabWidgetInfo("执行任务", self.tab_execute_task),
                TabWidgetInfo("执行反馈", self.feedback_page)
                ]

    def has_running_task(self) -> bool:
        return self.tab_execute_task.has_running_task()
