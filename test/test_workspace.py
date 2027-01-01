"""Desktop navigation with a temporary database and no remote services."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel, QPushButton, QSystemTrayIcon

from src.frame.dao import base_db
from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.dao.db_manager import db
from src.ui.ui_crm_connection import CrmConnectionPage
from src.ui.ui_main_window import MainWindow, configure_display
from src.ui.widgets.desktop_style import desktop_theme
from src.utils.sys_path_utils import SysPathUtils


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    global app
    if not QApplication.instance():
        configure_display()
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


def test_source_desktop_branding(desktop):
    header = desktop.device_header
    assert desktop.windowTitle() == header.findChild(QLabel, "brandName").text() == "小怪兽Test"
    icon = desktop.windowIcon().pixmap(32, 32).toImage()
    assert icon.hasAlphaChannel() and icon.pixelColor(0, 0).alpha() == 0
    assert not header.findChild(QLabel, "brandLogo").pixmap().isNull()


def test_device_name_elides_and_refreshes(desktop):
    page = desktop.crm_connection_page
    sidebar = desktop.nav_widget
    name = sidebar.device
    page.device_name = "DESKTOP-9QH263S"
    page.state_changed.emit()
    desktop.dashboard.show_batches(True, "", [])
    app.processEvents()
    assert name.text().endswith("…")
    assert name.fontMetrics().horizontalAdvance(name.text()) <= name.contentsRect().width()
    assert name.toolTip() == name.accessibleName() == page.device_name
    assert desktop.device_header.device.text() == page.device_name
    capture(desktop, "device-rounded")
    sidebar.toggle.click()
    page.device_name = "教务处课程学习专用运行终端 03"
    page.state_changed.emit()
    sidebar.toggle.click()
    app.processEvents()
    assert name.text().endswith("…") and name.toolTip() == page.device_name
    page.device_name = "终端 03"
    page.state_changed.emit()
    assert name.text() == page.device_name and not name.toolTip()


def test_status_bar_shares_window_inset(desktop):
    for width, height in ((1000, 700), (1210, 800)):
        desktop.resize(width, height)
        app.processEvents()
        bar = desktop.status_bar
        bounds = desktop.centralWidget().rect()
        inset = desktop.device_header.geometry().top()
        assert inset == 4
        assert bar.geometry() == bounds.adjusted(inset, height - inset - bar.height(), -inset, -inset)
        assert bar.isSizeGripEnabled() and desktop.running_label.isVisible()
    capture(desktop, "status-inset")


def test_activation_status_bar_text_alignment(desktop):
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
            patch.object(QSystemTrayIcon, "show"):
        window = MainWindow(is_need_activate=True)
    window.setAttribute(Qt.WA_DontShowOnScreen)
    try:
        window.resize(1000, 700)
        window.show()
        window.navigate("settings", "activation")
        window.on_activation_status_changed(True, "有效至 2027-01-11 16:41:38")
        window.update_running_indicator(False)
        app.processEvents()
        labels = (window.left_label, window.running_label, window.layer_label, window.right_label)
        background = next(b for b in window.status_bar.findChildren(QPushButton) if b.text() == "转入后台")
        for label in labels:
            assert label.isVisible() and label.alignment() & Qt.AlignVCenter
        controls = (*labels, window.running_indicator, background)
        centers = [c.mapTo(window.status_bar, c.rect().center()).y() for c in controls]
        assert max(centers) - min(centers) <= 1
        if directory := os.getenv("XGS_WORKSPACE_SCREENSHOTS"):
            assert window.status_bar.grab().save(str(Path(directory) / "activation-bar.png"))
    finally:
        window.hide()
        window.deleteLater()
        app.processEvents()


def test_crm_four_tabs_and_live_paging(desktop, monkeypatch):
    from types import SimpleNamespace
    from threading import Event
    from src.frame.services.crm_agent import ConnectionWorker
    from src.frame.services import resource_pool

    page = desktop.crm_connection_page
    worker = page.worker = ConnectionWorker(page.profile, page.manager, "test")
    worker.connection_profile = dict(device_id=3)
    worker.desktop.enabled = True
    monkeypatch.setattr(worker, "isRunning", lambda: True)
    monkeypatch.setattr(resource_pool, "usage", lambda: {"reserved":20})
    monkeypatch.setattr(page, "occupancy", lambda: (list(worker.active.values()), [], 54, 100))
    desktop.navigate("crm", "overview")
    page.connection_status("已连接 CRM")
    page.sync_intake("运行终端 03", False, True)
    try:
        data = worker.desktop
        data.first = data.result = ((False, 1, "all"), [], {"all":0})
        page.refresh_tasks()
        assert page.empty.isVisible() and not page.pager.isVisible()
        capture(desktop, "crm-empty")
        for i in range(45):
            run = SimpleNamespace(assignment=dict(task_id=8205-i, attempt_id=i+1,
                                  template=dict(key="course", operation="study", display_name="课程学习", revision="1.2")),
                                  finished=Event(), started=Event(), stop_requested=Event(), pause_requested=Event(),
                                  observation={"point":{"text":"学习进度 42%"}}, masked_account=f"138****{6205-i}")
            run.started.set()
            worker.active[i+1] = run
        worker.active[1].assignment["template"]["display_name"] = "成绩查询"
        worker.active[2].assignment["template"]["display_name"] = "学时核查"
        worker.active[2].observation["point"]["text"] = "正在读取学时"
        worker.active[4].observation["point"]["text"] = "登录成功"
        for i in range(5, 46):
            worker.active[i].assignment["task_id"] -= 1
            worker.active[i].masked_account = f"138****{6205-i}"
        worker.active[1].finished.set()
        worker.active[1].observation["point"]["text"] = "已取得成绩"
        worker.active[4].pause_requested.set()
        data.paused = {4}
        issues = [dict(name="课程学习", masked_account="138****6206", version="1.2", task_id=8206,
                       number=1, attempt_id=47, state="failed", decision=None, status="learning", percent=65, issue="execution_failed"),
                  dict(name="课程学习", masked_account="138****6201", version="1.2", task_id=8201,
                       number=1, attempt_id=46, state="review", decision=None, status="review")]
        data.first = data.result = ((False, 1, "all"), issues, {"all":2})
        desktop.resize(1032, 884)
        page.refresh_tasks()
        app.processEvents()
        assert page.capacity.free.text() == "1"
        assert page.tasks.rowCount() == 6 and page.page_label.text() == "1 / 8"
        assert page.tasks.item(0, 2).text() == "学习进度 65%"
        assert all(page.tabs.tabBar().rect().contains(page.tabs.tabBar().tabRect(i)) for i in range(4))
        assert page.filters["running"][0].text().endswith("43")
        assert page.filters["issues"][0].text().endswith("2")
        assert page.tasks.horizontalScrollBar().maximum() == 0
        capture(desktop, "crm-current")
        desktop.resize(1000, 700)
        app.processEvents()
        assert (desktop.width(), desktop.height()) == (1000, 700)
        assert page.tasks.horizontalScrollBar().maximum() == 0
        capture(desktop, "crm-compact")
        desktop.resize(1032, 884)
        page.next_page.click()
        assert page.visible_rows[0]["task"] == 8200
        page.filters["issues"][0].click()
        assert page.page == 1 and page.tasks.rowCount() == 2
        page.expand_task_row(0, 0)
        assert page.expanded.row == 0
        page.filters["paused"][0].click()
        assert page.expanded.row == -1 and page.tasks.rowCount() == 1
        assert page.visible_rows[0]["commands"][0][0] == "继续"
        with patch("src.ui.ui_crm_connection.QMessageBox.question", return_value=0):
            next(b for b in page.tasks.cellWidget(0,4).findChildren(QPushButton) if b.text()=="停止").click()
        assert not data.pending
        page.filters["waiting"][0].click()
        assert page.tasks.rowCount() == 1 and not page.visible_rows[0]["commands"]
        page.tabs.setCurrentWidget(page.history_page)
        assert data.view == (True, 1, "all")
        data.result = (data.view, [dict(issues[0], decision="handled", archived="2026-12-30T10:11:12Z")],
                       dict(all=1, handled=1, completed=0, stopped=0))
        page.refresh_tasks()
        assert page.tasks.isVisible() and not page.tasks.isColumnHidden(3)
        assert not page.visible_rows[0]["commands"]
        capture(desktop, "crm-history")
        page.filters["handled"][0].click()
        assert data.view == (True, 1, "handled")
        page.tabs.setCurrentWidget(page.setup_page)
        capture(desktop, "crm-device")
        worker.deliveries.waiting["sample"] = dict(nonce="sample", name="课程学习", number=2,
                                                  state="parameters", slots=[("登录节点","login_url")])
        worker.deliveries.history["previous"] = dict(nonce="previous", name="学时核查", number=1,
                                                    state="installed")
        page.refresh_tasks()
        page.tabs.setCurrentWidget(page.deliveries)
        capture(desktop, "crm-deliveries")
        page.deliveries.open_catalog()
        assert page.deliveries.table.isVisible()
        page.tabs.setCurrentWidget(page.overview_page)
        page.connection_status("正在重连")
        page.refresh_tasks()
        assert not page.pause_button.isEnabled() and "最后同步" in page.hint.text()
        assert not any(b.isEnabled() for b in page.tasks.cellWidget(3,4).findChildren(QPushButton)
                       if b.text() in ("暂停", "停止"))
    finally:
        page.worker = None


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
    crm_icon = desktop.dashboard.crm_heading_icon
    original_icon = crm_icon.pixmap().toImage()
    with patch.object(theme, "settings"):
        try:
            theme.set_theme("cyan" if old == "blue" else "blue")
            assert sidebar.buttons["logs"].isChecked()
            assert all(not b.icon().isNull() for b in sidebar.buttons.values())
            assert crm_icon.pixmap().toImage() != original_icon
            capture(desktop, "compact")
        finally:
            theme.set_theme(old)
    assert crm_icon.pixmap().toImage() == original_icon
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
