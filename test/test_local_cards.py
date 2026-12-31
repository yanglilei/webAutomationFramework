"""本地任务卡片与独立导航。使用临时工作簿，不启动任务。"""
import os
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QPushButton, QMessageBox, QStyleOptionTab

from test.test_batch_roster import setup, source, preview, selection
from test.test_workspace import desktop, capture


def button(root, text):
    return next(b for b in root.findChildren(QPushButton) if b.text() == text and b.isVisible())


def test_local_cards(desktop, setup, source):
    service, template, *_ = setup
    ids = service.save_excel(preview(template, selection(source, 2, 51), 10, policy="launch"))
    single = service.save_excel(preview(template, selection(source, 52, 52)))
    desktop.nav_widget.buttons["local"].click()
    center = desktop.running_center_page.running_center_widget
    page = center.tab_execute_task.full_automation_task_page
    batches = page.tbl_task_batch
    center.tabs.setCurrentIndex(3)
    assert center.feedback_page.isVisible() and desktop.view == "feedback"
    center.tabs.setCurrentIndex(1)
    assert center.tab_execute_task.semi_automation_task_page.isVisible()
    center.tabs.setCurrentIndex(0)
    rows, total = batches.get_records({}, 1, 10)
    assert total == 2 and rows[0]["id"] == single[0]
    batches.render_table(True, "", (rows, total))
    QApplication.processEvents()
    assert not batches.bulk.isVisible()
    assert not any(b.isVisible() and b.text() in ("重置状态", "释放资源", "关闭保留窗口")
                   for b in page.findChildren(QPushButton))
    with patch.object(page, "_submit") as submit:
        button(batches.table.cellWidget(0, 2), "开始运行").click()
        submit.assert_called_once_with(single)
        button(batches.table.cellWidget(1, 2), "开始运行").click()
        assert submit.call_args.args[0] == ids
        page.on_activation_status_changed(False, "")
        assert not button(batches.table.cellWidget(0, 2), "开始运行").isEnabled()
        page.on_activation_status_changed(True, "")
    with patch.object(batches, "configure_batch") as configure:
        button(batches.table.cellWidget(0, 2), "编辑").click()
        configure.assert_called_once_with(single[0], duplicate=False)
    with patch.object(batches, "do_delete") as remove, patch.object(QMessageBox, "question", return_value=QMessageBox.No):
        next(b for b in batches.table.cellWidget(0, 2).findChildren(QPushButton)
             if b.accessibleName() == "删除本批").click()
        remove.assert_not_called()
    button(batches.table.cellWidget(0, 2), "详情").click()
    QApplication.processEvents()
    assert batches.expanded.row == 0
    batches.render_table(True, "", batches.get_records({}, 1, 10))
    assert batches.expanded.row == 0
    capture(desktop, "single-detail")
    batches._close_details()
    batches.multi.click()
    assert batches.bulk.isVisible() and not batches.table.isColumnHidden(0)
    batches.select_all_current_page()
    assert set(batches.get_selected_ids()) == set(ids + single)
    batches.multi.click()
    assert not batches.get_selected_ids()
    batches._expand_page(False)
    assert batches.table.isRowHidden(2)
    batches._restore_expansion()
    assert not batches.table.isRowHidden(2)
    capture(desktop, "pending-group")

    # Exercise the compact and regular presentation of the same mixed list.
    for i, row in enumerate(rows[1:]):
        row.update(project_name="春季继续教育", task_tmpl_name="课程学习",
                   execute_status=2 if i == 0 else 1, action_id=10,
                   dispatch_state=["done", "running", "running", "queued", "queued"][i],
                   success_user=[8, 4, 2, 0, 0][i], fail_user=2 if i == 0 else 0,
                   feedback_timeout=2 if i == 1 else 0)
    solo = dict(rows[0], project_name="岗位能力提升", task_tmpl_name="成绩查询")
    running = dict(rows[1], id=23, group_no="s2", group_size=1, execute_status=1, dispatch_state="running",
                   success_user=4, fail_user=0, feedback_timeout=1)
    more = dict(rows[2], id=24, group_no="s3", group_size=1, project_name="职业资格培训", task_tmpl_name="学时核查",
                execute_status=2, dispatch_state="done", success_user=10, feedback_timeout=0)
    waiting = dict(rows[3], id=25, group_no="s4", group_size=1, execute_status=0, dispatch_state=None,
                   action_id=None, success_user=0, fail_user=0, feedback_timeout=0)
    mixed = [solo, running, waiting, more, *rows[1:]]
    with patch.object(page.task_manager, "schedule_messages",
                      return_value={rows[4]["batch_no"]: "预留 6/10 · 缺 4", rows[5]["batch_no"]: "等待上一批启动"}):
        batches.render_table(True, "", (mixed, 5))
        QApplication.processEvents()
        assert not batches.table.horizontalScrollBar().maximum()
        capture(desktop, "local-cards-compact")
        desktop.resize(1120, 1000)
        QApplication.processEvents()
        capture(desktop, "local-cards")
        if directory := os.getenv("XGS_WORKSPACE_SCREENSHOTS"):
            assert desktop.grab().save(str(Path(directory) / "local-cards-native.png"))
        with patch.object(batches, "configure_batch") as configure:
            button(batches.table.cellWidget(3, 2), "复制创建").click()
            configure.assert_called_once_with(24, duplicate=True)
        with patch.object(batches, "_control") as control:
            button(batches.table.cellWidget(1, 2), "停止本批").click()
            assert control.call_args.args[0] == [running] and control.call_args.args[2] == "stop"
            button(batches.table.cellWidget(4, 2), "暂停后续批次").click()
            assert control.call_args.args[2] == "pause"
        batches.render_table(True, "", ([rows[4]], 1))
        QApplication.processEvents()
        assert not any(b.isVisible() and b.text() == "停止整组" for b in batches.table.findChildren(QPushButton))
        assert button(batches.table.cellWidget(0, 2), "取消本批")

    with patch.object(page.task_manager, "retained_windows", return_value={more["batch_no"]: object()}):
        batches.render_table(True, "", ([more], 1))
        QApplication.processEvents()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No), patch.object(
                page.async_task_executor, "submit_task") as submit:
            button(batches.table.cellWidget(0, 2), "关闭保留窗口").click()
            submit.assert_not_called()
    batches.render_table(True, "", ([more], 1))
    QApplication.processEvents()
    assert not any(b.isVisible() and b.text() == "关闭保留窗口" for b in batches.table.findChildren(QPushButton))

def test_local_tabs_at_native_scale(desktop):
    desktop.nav_widget.buttons["local"].click()
    center = desktop.running_center_page.running_center_widget
    tabs = center.tabs
    if expected := os.getenv("XGS_EXPECT_DPR"):
        assert abs(tabs.devicePixelRatioF() - float(expected)) < 0.01
        assert QApplication.highDpiScaleFactorRoundingPolicy() == Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    assert tabs.elideMode() == Qt.ElideNone
    assert [tabs.tabText(i) for i in range(4)] == ["全自动任务", "半自动任务", "定时任务", "执行反馈"]
    for selected in range(tabs.count()):
        tabs.setCurrentIndex(selected)
        QApplication.processEvents()
        for i in range(tabs.count()):
            option = QStyleOptionTab()
            tabs.initStyleOption(option, i)
            assert option.text == tabs.tabText(i)
            rect = tabs.tabRect(i)
            assert tabs.rect().contains(rect)
            assert rect.width() >= tabs.label_size(i).width() + 16
            assert rect.height() >= tabs.label_size(i).height() + 12
        native = tabs.grab()
        assert abs(native.width() - tabs.width() * tabs.devicePixelRatioF()) <= 1
        if directory := os.getenv("XGS_WORKSPACE_SCREENSHOTS"):
            assert native.save(str(Path(directory) / f"native-tabs-{selected}.png"))
