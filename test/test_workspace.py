"""Desktop navigation with a temporary database and no remote services."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QPushButton, QSystemTrayIcon

from src.frame.dao import base_db
from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.dao.db_manager import db
from src.ui.ui_crm_connection import CrmConnectionPage
from src.ui.ui_main_window import MainWindow
from src.ui.widgets.desktop_style import desktop_theme
from src.utils.sys_path_utils import SysPathUtils


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    global app
    if not QApplication.instance():
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    monkeypatch.setattr(SysPathUtils, "get_data_file_dir", classmethod(lambda cls: str(tmp_path)))
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "workspace.db"))
    db.init_database()
    with patch.object(AsyncTaskScheduler(), "submit_task"), \
            patch.object(CrmConnectionPage, "start_worker"), \
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch("src.ui.ui_main_window.ActivationManager"), \
            patch("src.ui.running_center.ui_execute_task.ActivationManager"), \
            patch("src.ui.config_center.ui_quick_create.ActivationManager"):
        window = MainWindow(is_need_activate=False)
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.resize(1000, 700)
        window.show()
        app.processEvents()
        try:
            yield window
        finally:
            window.close()
            window.deleteLater()
            app.processEvents()


def capture(window, name):
    if directory := os.getenv("XGS_WORKSPACE_SCREENSHOTS"):
        app.processEvents()
        preview = window.grab().scaledToWidth(window.width(), Qt.SmoothTransformation)
        assert preview.save(str(Path(directory) / (name + ".png")))


def test_routes_and_shared_draft(desktop):
    w = desktop
    buttons = w.nav_widget.buttons
    assert list(buttons) == ["home", "local", "crm", "templates", "components", "projects", "logs", "settings"]
    assert w.tray is None and w.section == "home" and buttons["home"].isChecked()
    assert not w.crm_connection_page.bound and not w.dashboard.intake.isVisible()
    assert ("settings", "activation") not in w.header.buttons
    w.dashboard.show_batches(True, "", [])
    capture(w, "home-empty")
    w.dashboard.create.click()
    config = w.config_center_page.settings
    quick = config.tab_quick_create
    assert quick.isVisible() and w.running_center_page is None
    quick.path.setText("test-workbook.xlsx")
    capture(w, "quick")
    for section in ("templates", "components", "projects", "settings"):
        buttons[section].click()
        app.processEvents()
        assert buttons[section].isChecked()
        assert config.views[section].isVisible()
        assert config.views[section].layout().count() == 1
        capture(w, section)
    buttons["components"].click()
    w.header.buttons["components", "nodes"].click()
    app.processEvents()
    assert config.tab_node_page.isVisible()
    w.crm_connection_page.deliveries.view_copies.emit([42])
    assert config.tab_create_task.isVisible() and config.tab_create_task.copy_ids == (42,)
    assert buttons["templates"].isChecked()
    buttons["logs"].click()
    assert w.log_page.isVisible()
    buttons["crm"].click()
    assert w.crm_connection_page.setup_page.isVisible()
    buttons["local"].click()
    center = w.running_center_page.running_center_widget
    capture(w, "local")
    assert center.tab_execute_task.isVisible()
    w.header.buttons["local", "feedback"].click()
    assert center.feedback_page.isVisible()
    w.header.buttons["local", "batches"].click()
    center.tab_widget.setCurrentWidget(center.feedback_page)
    assert w.header.buttons["local", "feedback"].isChecked()
    w.header.buttons["local", "quick"].click()
    assert quick.isVisible() and quick.path.text() == "test-workbook.xlsx"
    assert not config.tab_widget.tabBar().isVisible()
    QTest.keyClick(config.tab_widget, Qt.Key_Tab, Qt.ControlModifier)
    assert center.tab_execute_task.isVisible() and w.header.buttons["local", "batches"].isChecked()
    QTest.keyClick(center.tab_widget, Qt.Key_Backtab, Qt.ControlModifier)
    assert quick.isVisible() and buttons["local"].isChecked()
    buttons["projects"].click()
    QTest.keyClick(config.tab_widget, Qt.Key_Tab, Qt.ControlModifier)
    assert config.views["projects"].isVisible()
    assert w.width() == 1000 and w.height() == 700


def test_activation_is_under_settings(desktop):
    window = MainWindow(is_need_activate=True)
    window.setAttribute(Qt.WA_DontShowOnScreen)
    try:
        window.show()
        window.navigate("settings")
        window.header.buttons["settings", "activation"].click()
        assert window.activation_page.isVisible()
        window.header.buttons["settings", "settings"].click()
        assert window.config_center_page.settings.views["settings"].isVisible()
    finally:
        window.close()


def test_sidebar_theme_and_keyboard(desktop):
    sidebar = desktop.nav_widget
    initial = sidebar.width()
    sidebar.toggle.click()
    assert sidebar.width() < initial
    assert all(b.toolTip() == b.accessibleName() for b in sidebar.buttons.values())
    QTest.keyClick(sidebar.buttons["logs"], Qt.Key_Space)
    assert desktop.log_page.isVisible()
    theme = desktop_theme()
    old = theme.name
    with patch.object(theme, "settings"):
        try:
            theme.set_theme("cyan" if old == "blue" else "blue")
            assert sidebar.buttons["logs"].isChecked()
            assert all(not b.icon().isNull() for b in sidebar.buttons.values())
            capture(desktop, "compact")
        finally:
            theme.set_theme(old)
    sidebar.toggle.click()
    assert sidebar.width() == initial


def test_dashboard_recent_and_open(desktop):
    w = desktop
    project = db.project_dao.add_one({"name": "示例项目", "remark": ""})
    template = db.task_tmpl_dao.add_one({
        "project_id": project, "name": "课程学习", "domain": "mock", "business_type": "learning",
        "login_interval": 5,
    })
    with db.get_db_connection(write=True) as conn:
        for i in range(7):
            conn.execute("""INSERT INTO tb_task_batch
                (batch_no,task_tmpl_id,task_tmpl_name,business_type,project_id,project_name,user_info,
                 execute_status,run_mode,total_user,fail_user)
                VALUES (?,?,?,'learning',?,'示例项目','{}',?,?,20,?)""",
                         (f"DEMO-{i}", template, ("课程学习", "成绩查询", "学时核查")[i % 3],
                          project, i % 4, 2, i % 2))
    data = db.task_batch_dao.recent_summaries()
    assert len(data) == 5 and data[0]["batch_no"] == "DEMO-6"
    assert not {"user_info", "global_config"} & data[0].keys()
    w.dashboard.show_batches(True, "", data)
    capture(w, "home-recent")
    from src.ui.running_center.ui_task_batch import UITaskBatch
    with patch.object(UITaskBatch, "show_batch") as show:
        w.dashboard.rows[0].click()
        show.assert_called_once_with(data[0]["id"], "DEMO-6")
        assert w.running_center_page.running_center_widget.tab_execute_task.semi_automation_task_page.isVisible()
    w.navigate("home")
    w.dashboard.show_batches(False, "private error", None)
    assert not any(row.isVisible() for row in w.dashboard.rows)
    assert "private" not in w.dashboard.recent.text()
    for text, page in (("设备连接", w.crm_connection_page.setup_page),
                       ("下发模板", w.crm_connection_page.deliveries)):
        next(b for b in w.dashboard.findChildren(QPushButton) if b.text() == text).click()
        assert page.isVisible()
        w.navigate("home")
