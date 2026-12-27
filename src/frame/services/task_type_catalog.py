"""CRM task-type display and offline catalog for desktop templates and batches."""
import json
from pathlib import Path

from PyQt5.QtCore import QObject, QSignalBlocker, pyqtSignal

from src.utils.sys_path_utils import SysPathUtils


DEFAULTS = {
    "learning": "课程学习", "exam": "考试", "login": "登录", "score": "成绩查询",
    "choose_course": "选课", "upload": "上传作业", "download": "下载证书", "collect": "采集信息",
}


class CatalogUpdates(QObject):
    changed = pyqtSignal()


updates = CatalogUpdates()


def canonical_type(code):
    return "learning" if code == "full" else code


def catalog_path():
    return Path(SysPathUtils.get_data_file_dir()) / "crm_task_types.json"


def task_types():
    try:
        rows = json.loads(catalog_path().read_text(encoding="utf-8"))
        if isinstance(rows, list) and rows and all(isinstance(row, dict) and
                isinstance(row.get("code"), str) and isinstance(row.get("name"), str) and
                isinstance(row.get("enabled"), bool) for row in rows):
            return rows
    except (OSError, ValueError):
        pass
    return [dict(code=key, name=label, enabled=True, existing_projects_only=False)
            for key, label in DEFAULTS.items()]


def update_task_types(rows):
    if not rows or rows == task_types():
        return
    path = catalog_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".partial")
    temp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)
    updates.changed.emit()


def type_labels(*, available_only=False):
    rows = task_types()
    labels = {row["code"]: row["name"] for row in rows
              if not available_only or (row["enabled"] and not row.get("existing_projects_only"))}
    if not available_only:
        labels["full"] = labels.get("learning", DEFAULTS["learning"])
        labels.setdefault("progress", "进度查询")
    return labels

class TaskTypeTable:
    @property
    def business_type_mapping(self):
        return type_labels()

    def watch_task_types(self):
        updates.changed.connect(self.refresh_task_types)

    def refresh_task_types(self):
        picker = self.query_widgets.get("business_type")
        if picker is not None:
            previous = picker.currentData()
            with QSignalBlocker(picker):
                picker.clear()
                picker.addItem("全部", None)
                for key, label in type_labels().items():
                    if key != "full":
                        picker.addItem(label, key)
                picker.setCurrentIndex(max(0, picker.findData(previous)))
        self.async_refresh_table()
