"""本地任务列表的单批卡片、组摘要和子批次行。"""
import json
from datetime import datetime, timezone
from functools import lru_cache

from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton,
                             QSizePolicy, QVBoxLayout, QWidget)

from src.frame.services import local_schedule
from src.ui.widgets.desktop_style import BORDER, CANVAS, MUTED, SELECTED, TEXT, desktop_theme

PRIMARY = "#235fe2"
STYLE = f"""
    QTableWidget#batchList, QTableWidget#batchList:focus {{
        background: {CANVAS}; border: none; outline: none; selection-background-color: {CANVAS};
    }}
    QFrame#batchCard, QFrame#groupTop, QFrame#groupBody, QFrame#groupEnd {{
        background: white; border: 1px solid {BORDER}; border-radius: 12px;
    }}
    QFrame#groupTop {{ border-bottom: none; border-bottom-left-radius: 0; border-bottom-right-radius: 0; }}
    QFrame#groupBody, QFrame#groupEnd {{ border-top: none; border-top-left-radius: 0; border-top-right-radius: 0; }}
    QFrame#groupBody {{ border-bottom-left-radius: 0; border-bottom-right-radius: 0; }}
    QFrame#groupColumns {{ background: #f6f8fb; border: 1px solid {BORDER}; }}
    QFrame[located="true"]#batchCard, QFrame[located="true"]#groupBody,
    QFrame[located="true"]#groupEnd {{ background: #edf5ff; }}
    QLabel[part="title"] {{ font-size: 16px; font-weight: 600; color: {TEXT}; }}
    QLabel[part="secondary"] {{ color: {MUTED}; font-size: 13px; }}
    QLabel[part="range"] {{ color: {PRIMARY}; font-size: 13px; font-weight: 600; }}
    QLabel[part="strong"] {{ color: #374e6b; font-weight: 600; }}
    QLabel[part="failed"] {{ color: #ca3342; font-weight: 600; }}
    QLabel[badge] {{ font-size: 12px; padding: 3px 8px; border-radius: 6px; }}
    QLabel[badge="muted"] {{ color: {MUTED}; background: #eff3f8; }}
    QLabel[badge="live"] {{ color: {PRIMARY}; background: #eef4fc; }}
    QLabel[badge="done"] {{ color: #077e69; background: #e3f8f1; }}
    QLabel[badge="warn"] {{ color: #985000; background: #fff3df; }}
    QLabel[badge="error"] {{ color: #c22c39; background: #fff0f0; }}
    QPushButton[cardAction] {{ border-color: {BORDER}; border-radius: 7px; padding: 5px 10px; }}
    QPushButton[cardAction="start"]:enabled, QPushButton[cardAction="start"]:focus {{
        color: white; background: {PRIMARY}; border-color: {PRIMARY}; font-weight: 600;
    }}
    QPushButton[cardAction="link"], QPushButton[cardAction="stop"], QPushButton[cardAction="small"] {{
        color: {PRIMARY}; background: transparent; border-color: transparent; padding: 4px;
    }}
    QPushButton[cardAction="stop"] {{ color: #cf3042; }}
    QPushButton[cardAction="small"] {{ color: {MUTED}; }}
    QPushButton[cardAction]:hover, QPushButton[cardAction]:focus {{ background: {SELECTED}; }}
    QPushButton[cardAction="start"]:enabled:hover {{ background: #104c91; }}
    QPushButton[cardAction]::menu-indicator {{ image: none; width: 0px; }}
    QProgressBar#batchProgress {{ background: #e5ecf6; border: none; border-radius: 3px; }}
    QProgressBar#batchProgress::chunk {{ background: {PRIMARY}; border-radius: 3px; }}
    QProgressBar#batchProgress[done="true"]::chunk {{ background: #08a48a; }}
    QLineEdit#batchSearch, QComboBox#batchState {{ border-radius: 7px; border-color: #d3dff0; }}
    QComboBox#batchState::drop-down {{ width: 20px; border: none; }}
    QComboBox#batchState::down-arrow {{ image: none; }}
    QPushButton[inlineLink="true"] {{ border: none; padding: 2px; color: {PRIMARY}; background: transparent; }}
    QPushButton[inlineLink="true"]:hover, QPushButton[inlineLink="true"]:focus {{ background: {SELECTED}; }}
    QPlainTextEdit#attempts {{ background: #f6f8fb; border: 0; padding: 3px 7px; color: {MUTED}; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0 0 0 3px; }}
    QScrollBar::handle:vertical {{ background: #c7d3e4; min-height: 28px; border-radius: 3px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""


@lru_cache(maxsize=64)
def icon(name, color=MUTED):
    pixmap = QPixmap(40, 40)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor(color), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

    def path(*points):
        for a, b in zip(points, points[1:]):
            p.drawLine(QPointF(*a), QPointF(*b))

    if name == "file":
        p.drawRoundedRect(4, 2, 12, 16, 1, 1)
        path((4, 6), (16, 6))
        path((4, 12), (16, 12))
        path((10, 6), (10, 18))
    elif name == "clock":
        p.drawEllipse(2, 2, 16, 16)
        path((10, 5), (10, 10), (13, 12))
    elif name == "person":
        p.drawEllipse(6, 2, 8, 8)
        p.drawArc(3, 11, 14, 12, 0, 180 * 16)
    elif name == "search":
        p.drawEllipse(2, 2, 12, 12)
        path((13, 13), (18, 18))
    elif name == "edit":
        path((3, 17), (4, 12), (14, 2), (18, 6), (8, 16), (3, 17))
        path((12, 4), (16, 8))
    elif name == "trash":
        path((2, 5), (18, 5))
        path((7, 5), (7, 2), (13, 2), (13, 5))
        path((4, 5), (5, 18), (15, 18), (16, 5))
        for x in (8, 12):
            path((x, 9), (x, 14))
    elif name == "play":
        path((5, 2), (17, 10), (5, 18), (5, 2))
    elif name == "pause":
        for x in (6, 14):
            path((x, 4), (x, 16))
    elif name == "add":
        path((3, 10), (17, 10))
        path((10, 3), (10, 17))
    elif name == "down":
        path((4, 7), (10, 13), (16, 7))
    elif name == "up":
        path((4, 13), (10, 7), (16, 13))
    p.end()
    return QIcon(pixmap)


class StateFilter(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        icon("down", desktop_theme().color(TEXT)).paint(painter, self.width()-23, (self.height()-16)//2, 16, 16)
        painter.end()


class ShortLabel(QLabel):
    def __init__(self, value, part="secondary"):
        super().__init__()
        self.value = value
        self.setProperty("part", part)
        self.setTextFormat(Qt.PlainText)
        self.setToolTip(value)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.setMinimumWidth(18)
        self.setText(value)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.value, Qt.ElideRight, self.width()))


def label(value, part="secondary"):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(str(value))
    widget.setProperty("part", part)
    return widget


def badge(value, tone):
    widget = label(value, "badge")
    widget.setProperty("badge", tone)
    widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    return widget


def action(text, callback=None, style="normal", symbol=None, tip=None):
    button = QPushButton(text)
    button.setProperty("cardAction", style)
    button.setCursor(Qt.PointingHandCursor)
    if callback:
        button.clicked.connect(lambda: callback())
    if symbol:
        color = {"start": "#ffffff", "link": PRIMARY, "normal": TEXT}.get(style, MUTED)
        button.setIcon(icon(symbol, desktop_theme().color(color)))
    if tip:
        button.setToolTip(tip)
        button.setAccessibleName(tip)
    return button


def pictogram(name):
    widget = QLabel()
    widget.setPixmap(icon(name, "#00876e" if name == "file" else MUTED).pixmap(15, 15))
    return widget


def progress(done, total, width):
    bar = QProgressBar()
    bar.setObjectName("batchProgress")
    bar.setProperty("done", bool(total and done >= total))
    bar.setTextVisible(False)
    bar.setRange(0, max(1, total))
    bar.setValue(min(done, total))
    bar.setFixedSize(width, 6)
    bar.setAccessibleName(f"已结束 {done} / {total} 人")
    return bar


def created(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        local = stamp.astimezone()
        return local.strftime("今天 %H:%M 创建" if local.date() == datetime.now().date() else "%m-%d %H:%M 创建")
    except ValueError:
        return str(value or "")


def status(record):
    code, state = record["execute_status"], record.get("dispatch_state")
    if code == 0:
        return "待运行", "muted"
    if code == 2:
        if not record["total_user"] and record["plan"]:
            return "已跳过", "muted"
        if record["fail_user"] or record["success_user"] < record["total_user"]:
            return "已结束", "muted"
        return "已完成", "done"
    if code == 3:
        return ("已停止" if state == "stopped" else "已取消"), "muted"
    if state == "queued":
        message = record.get("schedule", "")
        if message.startswith(("预留", "超过当前")):
            return "等待名额", "warn"
        return "等待调度", "muted"
    if state in ("confirm", "review", "paused"):
        return local_schedule.LABELS[state], "warn"
    if state == "stopping":
        return "停止中", "warn"
    return ("重试中" if record.get("rounds", 0) > 1 else "运行中"), "live"


def state_column(record):
    layout = QVBoxLayout()
    layout.setSpacing(2)
    layout.addWidget(badge(*status(record)), 0, Qt.AlignLeft)
    if record["feedback_timeout"]:
        layout.addWidget(badge(f"{record['feedback_timeout']} 人反馈超时", "warn"), 0, Qt.AlignLeft)
    elif record["dispatch_state"] == "queued" and record.get("schedule"):
        layout.addWidget(ShortLabel(record["schedule"]))
    return layout


def metadata(row, grouped):
    line = QHBoxLayout()
    line.setSpacing(6)
    if row["plan"]:
        line.addWidget(pictogram("file"))
        file = ShortLabel(row["file_name"])
        file.setMaximumWidth(230)
        file.setToolTip(row["range_tip"])
        line.addWidget(file)
        bounds = row["group_bounds"] if grouped else row["row_bounds"]
        rows = ShortLabel(bounds, "range")
        rows.setToolTip(row["range_tip"])
        rows.setMaximumWidth(155)
        line.addWidget(rows)
    else:
        line.addWidget(label({0: "无账号", 1: "表格名单", 2: "文本名单"}.get(row["user_mode"], "本地任务")))
    line.addSpacing(6)
    line.addWidget(pictogram("clock"))
    date = label(created(row["create_time"]))
    date.setToolTip(str(row["create_time"]))
    line.addWidget(date)
    line.addStretch()
    return line


def summary(owner, records, expanded):
    row = records[0]
    group = len(records) > 1
    frame = QFrame()
    frame.setObjectName("groupTop" if group and expanded else "batchCard")
    layout = QHBoxLayout(frame)
    layout.setContentsMargins(15, 6, 12, 6)
    layout.setSpacing(6)
    if group:
        toggle = action("", lambda: owner._toggle_group(row["group_no"], expanded), "link",
                        "up" if expanded else "down", "收起任务组" if expanded else "展开任务组")
        toggle.setEnabled(not owner.multi.isChecked())
        layout.addWidget(toggle, 0, Qt.AlignTop)
    body = QVBoxLayout()
    body.setSpacing(4)
    top = QHBoxLayout()
    top.setSpacing(8)
    project = row["project_name"] or ""
    template = row["task_tmpl_name"] or ""
    if project and template.endswith("-" + project):
        template = template[:-len(project)-1]
    title = ShortLabel(" · ".join(filter(None, (project, template))), "title")
    title.setToolTip(f"{project} · {row['task_tmpl_name']}\n{row['batch_no']}")
    top.addWidget(title)
    completed = sum(r["success_user"] for r in records)
    failed = sum(r["fail_user"] for r in records)
    total = sum(r["total_user"] for r in records)
    active = [r for r in records if r["execute_status"] == 1]
    pending = [r for r in records if r["execute_status"] == 0]
    if group:
        current = next((r for r in active if r["dispatch_state"] == "running"), (active or pending or records)[0])
        state = status(current) if active or pending else (
            ("已完成", "done") if completed == total and total else ("已结束", "muted"))
        top.addWidget(badge(*state))
    else:
        top.addWidget(badge(*status(row)))
        if active and total:
            top.addWidget(label(f"已结束 {completed+failed} / {total} 人", "strong"))
            top.addWidget(progress(completed+failed, total, 62))
        elif pending and row.get("account_label"):
            top.addWidget(pictogram("person"))
            top.addWidget(label(row["account_label"], "strong"))
        elif pending and total:
            top.addWidget(label(f"{total} 人", "strong"))
        elif completed or failed:
            top.addWidget(label(f"成功 {completed} 人", "strong"))
        if failed:
            top.addWidget(badge(f"失败 {failed} 人", "error"))
        if row["feedback_timeout"]:
            top.addWidget(badge(f"{row['feedback_timeout']} 人反馈超时", "warn"))
    ident = f"组 {row['group_id']}" if group else f"批次 {row['id']}"
    if not group and row.get("group_size", 0) > 1:
        ident += f" · 第 {row['ordinal']} 批"
    number = label(ident)
    number.setToolTip(row["group_no"] if group else row["batch_no"])
    if row.get("schedule"):
        frame.setToolTip(row["schedule"])
    top.addWidget(number)
    top.addStretch()
    body.addLayout(top)
    body.addLayout(metadata(row, group))
    if group:
        plan = json.loads(row["plan"])
        policy = "顺序启动" if plan.get("policy") == "launch" else "逐批完成"
        bottom = QHBoxLayout()
        bottom.setSpacing(14)
        bottom.addWidget(label(f"{total} 人 · {len(records)} 批"))
        bottom.addWidget(label(policy))
        bottom.addWidget(label(f"成功 {completed} 人"))
        if failed:
            bottom.addWidget(label(f"失败 {failed} 人", "failed"))
        if len(records) < row["group_size"]:
            bottom.addWidget(label("仅统计筛选结果"))
        bottom.addStretch()
        body.addLayout(bottom)
        frame.setToolTip(f"{policy} · 间隔 {plan.get('gap',0)} 秒")
    elif row["dispatch_state"] == "queued" and row.get("schedule"):
        body.addWidget(ShortLabel(row["schedule"]))
    layout.addLayout(body, 1)
    owner.add_actions(layout, records, group)
    return frame


def child(owner, record=None, last=False):
    frame = QFrame()
    frame.setObjectName(("groupEnd" if last else "groupBody") if record else "groupColumns")
    line = QHBoxLayout(frame)
    line.setContentsMargins(16, 2, 12, 2)
    line.setSpacing(0)
    columns = []
    for width in (20, 22, 15, 8, 10, 25):
        column = QWidget()
        column.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        slot = QHBoxLayout(column)
        slot.setContentsMargins(0, 0, 0, 0)
        slot.setSpacing(2)
        line.addWidget(column, width)
        columns.append(slot)
    if record is None:
        for slot, name in zip(columns, ("批次 / 原表", "状态", "已结束", "成功", "失败", "操作")):
            slot.addWidget(label(name))
        return frame
    total, ok, fail = record["total_user"], record["success_user"], record["fail_user"]
    info = QVBoxLayout()
    info.setSpacing(2)
    info.addWidget(label(f"第 {record['ordinal']} 批", "strong"))
    rows = ShortLabel(record["row_bounds"])
    rows.setToolTip(record["range_tip"])
    info.addWidget(rows)
    columns[0].addLayout(info)
    columns[1].addLayout(state_column(record))
    count = QVBoxLayout()
    count.setSpacing(5)
    count.addStretch()
    count.addWidget(label(f"{ok+fail} / {total}", "strong"))
    count.addWidget(progress(ok+fail, total, 68))
    count.addStretch()
    columns[2].addLayout(count)
    columns[2].addStretch()
    columns[3].addWidget(label(ok, "strong"))
    columns[4].addWidget(badge(f"{fail} 人", "error") if fail else label("—"), 0, Qt.AlignLeft)
    owner.add_actions(columns[5], [record], False, child=True)
    columns[5].addStretch()
    return frame


def card_row(owner, records, index, expanded):
    """组合摘要与第一个子行，保持实际批次索引和行下详情索引一致。"""
    row = records[index]
    group = len(records) > 1
    last = index == len(records) - 1
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setSpacing(0)
    gap = 10 if last or not expanded else 0
    layout.setContentsMargins(0, 0, 0, gap)
    height = gap
    if index == 0:
        header = summary(owner, records, expanded)
        header.setProperty("located", not group and owner._located_batch_id == row["id"])
        layout.addWidget(header)
        height += 94 if group or (row["dispatch_state"] == "queued" and row.get("schedule")) else 68
        if group and expanded:
            layout.addWidget(child(owner), 0)
            header.setFixedHeight(94)
            layout.itemAt(1).widget().setFixedHeight(34)
            height += 34
    if group and expanded:
        content = child(owner, row, last)
        content.setProperty("located", owner._located_batch_id == row["id"])
        layout.addWidget(content)
        height += 62 if row["feedback_timeout"] or row["dispatch_state"] == "queued" else 54
    widget.setFixedHeight(height)
    return widget
