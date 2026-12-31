"""Isolated desktop process used by the CRM HTTP integration test."""
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication, QInputDialog, QMessageBox

from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.frame.services.batch_service import BatchService
from src.ui.ui_crm_connection import CrmConnectionPage
from src.utils.sys_path_utils import SysPathUtils
from test.test_crm_remote_execution import prepare_query_template


def main():
    options = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    work = Path(options["work"])
    work.mkdir()
    (work / "data").mkdir()
    root = Path(SysPathUtils.get_root_dir())
    browser = Path(os.getenv("MONSTER_SMOKE_BROWSER") or root / "Chrome/Application/chrome.exe")
    app = QApplication([])
    with patch.object(SysPathUtils, "get_root_dir", return_value=str(work)), \
            patch.object(SysPathUtils, "get_config_file_dir", return_value=str(root / "conf")), \
            patch.object(base_db, "DB_FILE_PATH", str(work / "config.db")):
        binding = prepare_query_template(work, root, browser, options.get("workspace_url"))
        page = CrmConnectionPage("integration-test")
        if "initial_limit" in options:
            page.limits.edit(options["initial_limit"], page.limits.state, False)
        page.address.setText(options["address"])
        page.name.setText(options.get("name", "浏览器联调工作站"))
        page.code.setText(options["code"])
        page.connect_device()
        local_batch = None
        if options.get("local_start"):
            component = work / "components/others/local_management_probe.py"
            component.parent.mkdir(parents=True)
            component.write_text("""import asyncio
from src.frame.base.base_task_node import BasePYNode
class ProbeNode(BasePYNode):
    async def execute(self, context):
        await self.load_url("data:text/html,<title>local probe</title>")
        await asyncio.sleep(self.node_config["node_params"].get("delay", 0))
        self.pack_result()
        return True
""", encoding="utf-8")
            project = db.project_dao.add_one({"name":"本地纳管测试","remark":""})
            template = db.task_tmpl_dao.add_one(dict(project_id=project,domain="local",name="本地纳管测试",
                                                     business_type="progress",login_interval=0,is_quit_browser_when_finished=1))
            a = db.node_dao.add_one(dict(code="local-a",name="等待安全节点",type="task",
                                         component_path=str(component),node_params={"delay":12}))
            b = db.node_dao.add_one(dict(code="local-b",name="后续节点",type="task",component_path=str(component)))
            db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(template,[{"node_id":a,"next_node_id":b},{"node_id":b}],start_node_id=a)
            local_batch = BatchService().create(template,0,{})
        local_started = False
        edited = False
        try:
            deadline = time.monotonic() + 80
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                while time.monotonic() < deadline and not Path(options["stop"]).exists():
                    app.processEvents()
                    if not edited and page.bound and (work/"edit-limit").exists():
                        page.limits.edit(12, page.limits.state, True)
                        edited = True
                    if (work/"disconnect").exists() and local_started:
                        if page.worker and page.worker.isRunning():
                            page.worker.stop()
                        elif not (work/"offline-success").exists():
                            with db.task_batch_dao.get_db_connection() as conn:
                                row = conn.execute("SELECT execute_status,success_user FROM tb_task_batch WHERE id=?",
                                                   (local_batch,)).fetchone()
                            if row and row[0] == 2 and row[1] == 1:
                                (work/"offline-success").touch()
                    if local_batch and not local_started and Path(options["local_start"]).exists():
                        page.manager.start_ids([local_batch])
                        local_started = True
                    time.sleep(.03)
            if not Path(options["stop"]).exists():
                raise RuntimeError("integration test timed out")
        finally:
            page.shutdown()
            app.processEvents()


if __name__ == "__main__":
    main()
