"""Visible, isolated desktop for the CRM 5080 operator walkthrough."""
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from src.utils.sys_path_utils import SysPathUtils


def main():
    root = Path(__file__).resolve().parents[1]
    browser = root / "Chrome" / "Application" / "chrome.exe"
    if not browser.is_file():
        raise SystemExit("未找到小怪兽自带的 Chromium，请核对 Chrome/Application/chrome.exe。")
    work = root / "tmp" / "crm-5080-demo"
    (work / "data").mkdir(parents=True, exist_ok=True)
    ready = work / "template-ready"
    app = QApplication([])
    with patch.object(SysPathUtils, "get_root_dir", return_value=str(work)), \
            patch.object(SysPathUtils, "get_config_file_dir", return_value=str(root / "conf")):
        from src.ui.ui_crm_connection import CrmConnectionPage
        from test.test_crm_remote_execution import prepare_query_template

        if not ready.exists() and not (work / "manifest.json").exists():
            prepare_query_template(work, root, browser)
            ready.touch()
        page = CrmConnectionPage("5080-demo")
        page.setWindowTitle("小怪兽 · 5080 联调演示")
        page.address.setText("http://127.0.0.1:5080")
        page.address.setReadOnly(True)
        page.name.setText("小怪兽 5080 演示机")
        page.resize(740, 460)
        app.aboutToQuit.connect(page.shutdown)
        page.show()
        return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
