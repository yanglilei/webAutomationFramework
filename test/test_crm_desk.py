"""Offscreen tests. No real device profile, network, platform or business database."""
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from threading import Event

import pytest
from PyQt5.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.frame.services.crm_agent import ConnectionWorker, DeviceProfile
from src.utils.sys_path_utils import SysPathUtils


def test_local_pause_does_not_cancel_running_work(tmp_path):
    worker = ConnectionWorker(DeviceProfile(tmp_path / "profile.bin"), None, "test")
    assert worker.can_claim(1, {})
    worker.paused_intake.set()
    assert not worker.can_claim(1, {"accepting": True})
    assert not worker.shutdown.is_set()
    worker.paused_intake.clear()
    assert not worker.can_claim(1, {"accepting": False})
    assert not worker.can_claim(1, {"local_paused": True})
    assert worker.can_claim(1, {"accepting": True})
    worker.stop()
    assert not worker.can_claim(1, {})


@pytest.mark.parametrize("bound", [True, False])
def test_navigation_and_exit_protection(tmp_path, monkeypatch, bound):
    from PyQt5.QtCore import Qt
    from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
    from src.ui.ui_main_window import MainWindow
    from src.ui.ui_crm_connection import CrmConnectionPage

    if not QApplication.instance():
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    global app
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("单独运行此文件需要 QApplication")
    app.setStyle("Fusion")
    monkeypatch.setattr(SysPathUtils, "get_data_file_dir", classmethod(lambda cls: str(tmp_path)))
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "test.db"))
    db.init_database()
    if bound:
        DeviceProfile(tmp_path / "crm_device.bin").save({"token": "mock", "address": "http://127.0.0.1"})
    with patch.object(AsyncTaskScheduler(), "submit_task"), patch.object(CrmConnectionPage, "start_worker"), \
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
            patch.object(QSystemTrayIcon, "show"), \
            patch("src.ui.ui_main_window.ActivationManager"), \
            patch("src.ui.running_center.ui_execute_task.ActivationManager"), \
            patch("src.ui.config_center.ui_quick_create.ActivationManager"):
        if not bound:
            setup = CrmConnectionPage("test")
            assert not setup.bound and setup.tabs.currentIndex() == 1
            setup.close()
            return
        window = MainWindow(is_need_activate=False)
        window.setAttribute(Qt.WA_DontShowOnScreen)
        page = window.crm_connection_page
        try:
            assert window.stacked_widget.currentWidget() is window.dashboard
            window.nav_widget.buttons["crm"].click()
            assert window.stacked_widget.currentWidget() is page
            assert page.tabs.currentIndex() == (0 if bound else 1)
            worker = ConnectionWorker(page.profile, page.manager, "test")
            page.worker = worker
            assert [page.tabs.tabText(i) for i in range(page.tabs.count())] == ["本机运行", "设备连接", "下发模板"]
            assert not hasattr(page, "export_local")
            assert not hasattr(page, "export_dialog")
            with patch.object(worker, "isRunning", return_value=True):
                page.sync_intake("测试电脑", False, True)
                page.connection_status("已连接 CRM · 已提供 1 个模板")
                template = dict(key="sample", revision="1", operation="score", display_name="成绩查询")
                worker.capacity = 5
                worker.active[1] = SimpleNamespace(assignment={"task_id": 18, "template": template},
                                                 finished=Event(), pause_requested=Event(),
                                                 stop_requested=Event(), started=Event())
                worker.active[1].started.set()
                worker.local_active[2] = SimpleNamespace(batch_no="本地批次 02", slots=2, total=10,
                                                       counts=lambda: (6, 0), finished=Event(),
                                                       pause_requested=Event(), stop_requested=Event())
                page.refresh_tasks()
                assert page.tasks.rowCount() == 2 and "3 / 5" in page.overview.text()
                assert page.tasks.item(0, 0).text() == "成绩查询"
                if os.getenv("CRM_UI_SCREENSHOTS"):
                    window.show()
                    app.processEvents()
                    path = Path(os.environ["CRM_UI_SCREENSHOTS"]) / "execution-desktop.png"
                    assert window.grab().save(str(path))
                window.nav_widget.buttons["home"].click()
                window.dashboard.refresh_status()
                assert window.dashboard.available.text().endswith("2 / 5")
                assert window.dashboard.remote_rows[0].title.text() == "成绩查询"
                assert window.dashboard.intake.isEnabled()
                window.dashboard.intake.click()
                assert worker.paused_intake.is_set() and not worker.shutdown.is_set()
                assert not window.dashboard.intake.isEnabled()
                page.sync_intake("测试电脑", True, True)
                assert page.pause_button.text() == "恢复接单"
                page.sync_intake("测试电脑", True, False)
                assert not page.pause_button.isEnabled()
                window.dashboard.refresh_status()
                assert not window.dashboard.intake.isEnabled()
                window.dashboard.remote_rows[0].click()
                assert page.tabs.currentWidget() is page.overview_page
                window.nav_widget.buttons["local"].click()
                assert window.stacked_widget.currentWidget() is window.running_center_page
                center = window.running_center_page.running_center_widget
                assert center.tab_widget.tabText(1) == "执行反馈"
                for batches in (center.tab_execute_task.full_automation_task_page,
                                center.tab_execute_task.semi_automation_task_page):
                    center.tab_widget.setCurrentIndex(0)
                    with patch.object(batches.tbl_task_batch, "get_selected_rows", return_value=[{"batch_no":"B1"}]):
                        batches.tbl_task_batch.view_feedback()
                    assert center.tab_widget.currentWidget() is center.feedback_page
                    assert center.feedback_page.batch.currentData() == "B1"
                assert not worker.shutdown.is_set()
                window.nav_widget.buttons["crm"].click()
                with patch.object(QMessageBox, "exec_", return_value=0):
                    assert not window.close()
                assert not worker.shutdown.is_set()
                if window.tray:
                    window.restore_window()
                    assert window.isVisible()
                    window.hide()
                    window.on_tray_activated(QSystemTrayIcon.Trigger)
                    assert window.isVisible()
        finally:
            page.worker = None
            window.close()
