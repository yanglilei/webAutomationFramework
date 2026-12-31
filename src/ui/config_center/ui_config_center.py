from typing import List
from PyQt5.QtCore import pyqtSignal

from PyQt5.QtWidgets import QVBoxLayout, QWidget

from src.frame.base.ui.base_ui import TabWidgetInfo, BaseTabWidget
from src.ui.config_center.ui_quick_create import QuickCreatePage
from src.ui.widgets.desktop_style import TABS, use_theme


class ConfigCenterWidget(BaseTabWidget):
    create_requested = pyqtSignal(int)
    def __init__(self):
        self.tab_quick_create = QuickCreatePage()
        self.tab_create_task = None
        self.tab_node_page = None
        self.tab_project_page = None
        self.tab_data_dict_page = None
        super().__init__()
        use_theme(self.tab_widget, TABS)
        self.tab_widget.currentChanged.connect(self.refresh_active_page)

    def refresh_active_page(self, index):
        if index < 0:
            return
        slot = self.tab_widget.widget(index)
        key = slot.property("viewKey")
        if key == "quick":
            self.tab_quick_create.refresh_templates()
            return

        if slot.layout() is None:
            page = self._create_page(key)
            layout = QVBoxLayout(slot)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(page)
        elif key == "components":
            self.components.refresh()
        elif key == "nodes":
            self.tab_node_page.async_refresh_table()
        elif key == "templates":
            self.tab_create_task.async_refresh_table()

    def _create_page(self, key):
        if key == "templates":
            from src.ui.config_center.ui_template_manager import TemplateManagerPage

            self.tab_create_task = TemplateManagerPage()
            self.tab_create_task.create_requested.connect(self.create_requested)
            return self.tab_create_task
        if key == "nodes":
            from src.ui.config_center.ui_node import NodePage

            self.tab_node_page = NodePage()
            return self.tab_node_page
        if key == "components":
            from src.ui.config_center.ui_components import ComponentPage
            self.components = ComponentPage()
            return self.components

        if key == "projects":
            from src.ui.config_center.ui_project import ProjectPage

            self.tab_project_page = ProjectPage()
            return self.tab_project_page

        from src.ui.config_center.ui_global_settings import GlobalSettingsPage

        self.tab_data_dict_page = GlobalSettingsPage()
        return self.tab_data_dict_page

    def add_tab_widgets(self) -> List[TabWidgetInfo]:
        self.views = {}
        tabs = []
        for key, label in (("quick", "快速创建"), ("templates", "本地模板"), ("nodes", "节点列表"),
                           ("components", "组件管理"), ("projects", "项目列表"), ("settings", "全局设置")):
            page = self.tab_quick_create if key == "quick" else QWidget()
            page.setProperty("viewKey", key)
            self.views[key] = page
            tabs.append(TabWidgetInfo(label, page))
        return tabs

    def show_view(self, key):
        page = self.views[key]
        if self.tab_widget.currentWidget() is page:
            self.refresh_active_page(self.tab_widget.currentIndex())
        else:
            self.tab_widget.setCurrentWidget(page)
