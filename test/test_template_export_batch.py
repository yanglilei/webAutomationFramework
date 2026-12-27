"""One-way delivery, local copies and offline quick creation."""
from unittest.mock import patch

import pytest
from PyQt5.QtWidgets import QApplication, QCheckBox, QDialog, QTableWidget

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.services.batch_service import BatchService
from src.frame.services.crm_agent import Protocol
from src.frame.services.crm_local_copy import list_received
from src.frame.services.crm_review import mark_formal
from src.frame.services.template_service import TemplateService, enabled_local
from src.ui.ui_crm_deliveries import CopyJob, DeliveryPage
from test.test_crm_inventory import local


@pytest.fixture
def received(local, tmp_path):
    folder = tmp_path / "components"
    folder.mkdir()
    (folder / "test.py").write_text("# test", encoding="utf8")
    node = db.node_dao.add_one(dict(code="login", name="入口", type="monitor",
                                    component_path="components/test.py", node_params={}))
    refs = []
    for i in range(11):
        pk = db.task_tmpl_dao.add_one(dict(name=f"历史模板{i}", domain="测试", project_id=local,
                                           business_type="full", login_interval=0))
        db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(
            pk, [dict(node_id=node, next_node_id=node)], start_node_id=node)
        refs.append(dict(template_id=pk, key=f"old{i}", revision="1"))
    mark_formal(refs, refs)
    return list_received(None, legacy=True)[0]


def test_local_only_and_retry(received, tmp_path):
    service = TemplateService()
    assert service.list({}, source="local")[1] == 0
    with pytest.raises(BusinessException, match="复制到本地"):
        BatchService().create(received[0]["id"], 0, None)
    job = CopyJob(received[:2], True, lambda: None, None)
    with patch("src.frame.services.crm_local_copy.snapshot_service.validate",
               side_effect=[BusinessException("失败"), None]):
        job.run()
    assert len(job.copied) == 1 and len(job.failed) == 1, job.failed
    assert len(list((tmp_path / "components/crm_copies").iterdir())) == 1
    retry = CopyJob([row for row, _ in job.failed], True, lambda: None, None)
    retry.run()
    again = CopyJob(received[:2], False, lambda: None, None)
    again.run()
    assert not retry.failed and not again.failed
    rows, total = service.list({}, source="local")
    assert total == len({r["name"] for r in rows}) == 4
    with service.dao.get_db_connection() as conn:
        assert {r["id"] for r in enabled_local(conn)} == {job.copied[0][0], retry.copied[0][0]}
    BatchService().create(job.copied[0][0], 0, None)
    with pytest.raises(BusinessException):
        BatchService().create(again.copied[0][0], 0, None)


def test_preview_across_pages(received):
    app = QApplication.instance() or QApplication([])
    page = DeliveryPage(lambda: None, None)
    for num in (1, 2):
        page.page_num = num
        page.render_table(True, "", page.get_records({"identity": None}, num, 10))
        page.select_all_current_page()
    assert len(page.get_selected_rows()) == 11

    def confirm(dialog):
        assert dialog.findChild(QTableWidget).rowCount() == 11
        auto = dialog.findChild(QCheckBox)
        assert auto.isChecked()
        auto.setChecked(False)
        return QDialog.Accepted

    with patch.object(page, "start_copy") as start:
        with patch.object(QDialog, "exec_", return_value=QDialog.Rejected):
            page.confirm_copy()
        start.assert_not_called()
        with patch.object(QDialog, "exec_", confirm):
            page.confirm_copy()
        rows, enable = start.call_args.args
        assert len(rows) == 11 and not enable
    page.reset()
    assert not page.get_selected_rows()
    page.deleteLater()
    app.processEvents()


def test_view_copies_and_quick_selection(received):
    from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
    from src.ui.config_center.ui_config_center import ConfigCenterWidget

    app = QApplication.instance() or QApplication([])
    with patch.object(AsyncTaskScheduler(), "submit_task"), patch("src.ui.config_center.ui_quick_create.ActivationManager"):
        settings = ConfigCenterWidget()
        quick = settings.tab_quick_create
        assert quick.templates.count() == 0
        enabled = CopyJob(received[:1], True, lambda: None, None)
        disabled = CopyJob(received[:1], False, lambda: None, None)
        enabled.run()
        disabled.run()
        first, second = enabled.copied[0][0], disabled.copied[0][0]
        quick.refresh_templates()
        assert quick.templates.count() == 1 and quick.templates.itemData(0) == first
        settings.tab_widget.setCurrentIndex(1)
        page = settings.tab_create_task
        page.show_copies([second])
        assert [r["id"] for r in page.get_records(page.build_query_condition())[0]] == [second]
        page.show_all.click()
        assert {r["id"] for r in page.get_records(page.build_query_condition())[0]} == {first, second}
        settings.deleteLater()
        app.processEvents()


def test_copy_dialog_retries_only_failures(received):
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QMessageBox
    from src.frame.services.crm_local_copy import copy_received

    app = QApplication.instance() or QApplication([])
    page = DeliveryPage(lambda: None, None)
    attempted, viewed, results = [], [], []
    page.view_copies.connect(viewed.extend)

    def copy(row, enable, binding):
        attempted.append(row["id"])
        if len(attempted) == 1:
            raise BusinessException("暂时失败")
        return copy_received(row, enable, binding)

    def decide(box):
        results.append(box.text())
        text = "仅重试失败项" if len(results) == 1 else "查看本地副本"
        next(button for button in box.buttons() if button.text() == text).click()
        return 0

    with patch("src.ui.ui_crm_deliveries.copy_received", copy), patch.object(QMessageBox, "exec_", decide):
        try:
            page.start_copy(received[:2], False)
            for _ in range(300):
                QTest.qWait(10)
                if page.job is None:
                    break
            assert page.job is None
        finally:
            page.shutdown()
    assert attempted == [received[i]["id"] for i in (0, 1, 0)]
    assert results == ["复制成功 1 份，失败 1 份", "复制成功 1 份，失败 0 份"]
    assert len(viewed) == 1
    assert TemplateService().list({"status": 0}, source="local")[1] == 2
    page.deleteLater()
    app.processEvents()


def test_no_outbound_template_requests():
    client = Protocol("http://127.0.0.1")
    with patch.object(client.session, "post") as post:
        for url in ("/templates/inventory", "/templates/submit", "/templates/submission-status",
                    "/template-imports", "/template-imports/status", "/templates/match", "/templates/batch-match"):
            with pytest.raises(BusinessException, match="停用"):
                client.post(url, {})
        post.assert_not_called()
    client.close()
