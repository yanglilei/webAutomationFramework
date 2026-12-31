import atexit
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.utils.process_utils import ProcessUtils

sys.coinit_flags = 2
from PyQt5.QtCore import QEvent, Qt, pyqtSignal, QSharedMemory, QSystemSemaphore, QTimer, QThread, qInstallMessageHandler
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QStackedWidget,
    QVBoxLayout, QHBoxLayout, QLabel, QStyleFactory, QPushButton, QTextEdit, QMessageBox, QStatusBar,
    QTextBrowser, QGroupBox, QMenu, QSystemTrayIcon
)

from src.frame.common import constants
from src.frame.common.activate_manager import ActivationManager
from src.frame.common.common import release
from src.frame.common.qt_log_redirector import LOG, qt_logger
from src.frame.dao.db_manager import db
from src.frame.services.execution_service import has_running_task
from src.ui.config_center.ui_config_center import ConfigCenterWidget
from src.ui.ui_crm_connection import CrmConnectionPage
from src.ui.ui_dashboard import Dashboard
from src.ui.widgets.desktop_style import MUTED, NAVIGATION, SUCCESS, set_tone, use_theme
from src.ui.widgets.workspace import SectionHeader, Sidebar, SUBPAGES
from src.ui.widgets.crm_widgets import DeviceHeader
from src.ui.running_center.ui_log import LogPage as StructuredLogPage
from src.utils.sys_path_utils import SysPathUtils


# ======================== 页面基类（可选，用于统一页面规范） ========================
class BasePage(QWidget):
    """所有业务页面的基类，定义统一接口，提升扩展性"""
    # 定义通用信号（如页面需要向主窗口发送消息）
    message_signal = pyqtSignal(str, str)  # (消息类型, 消息内容)：info/warning/error

    def __init__(self, parent=None):
        super().__init__(parent)
        self.init_ui()

    def init_ui(self):
        """每个页面需实现自己的UI初始化"""
        raise NotImplementedError("子类必须实现init_ui方法")

    def refresh_data(self):
        """可选：页面数据刷新接口（统一刷新逻辑）"""
        pass


# ======================== 具体业务页面实现 ========================
class ConfigCenterPage(BasePage):
    """1. 模板选择页面"""
    batch_open_requested = pyqtSignal(int)


    def init_ui(self):
        ly_main = QVBoxLayout()
        self.settings = settings = ConfigCenterWidget()
        settings.tab_quick_create.batch_open_requested.connect(self.batch_open_requested)
        ly_main.addWidget(settings)
        self.setLayout(ly_main)

@dataclass(init=False)
class LogPage(BasePage):
    tb_log_info: QTextBrowser = None
    gb_log_info: QGroupBox = None

    def init_ui(self):
        self.log_page = StructuredLogPage(self)
        self.tb_log_info = self.log_page.detail_text
        QVBoxLayout(self).addWidget(self.log_page)

class RunningCenterPage(BasePage):
    """2. 运行中心页面"""

    def init_ui(self):
        from src.ui.running_center.ui_running_center import RunningCenterWidget

        ly_main = QVBoxLayout()
        ly_main.setContentsMargins(18, 6, 18, 8)
        self.running_center_widget = RunningCenterWidget()
        ly_main.addWidget(self.running_center_widget)
        self.setLayout(ly_main)
        ActivationManager().update_remaining_time()

    def has_running_task(self):
        return self.running_center_widget.has_running_task()


class ActivationPage(BasePage):
    """3. 激活页面"""
    # 激活状态改变信号，可监听该信号用于更新激活的状态和时间
    activation_status_changed = pyqtSignal(bool, str)

    def __init__(self, parent=None):
        self.btn_revoke = None
        self.btn_renewal = None
        self.btn_active = None
        self.te_key = None
        self.btn_copy = None
        self.lb_mac: Optional[QLabel] = None
        self.ly_mac_btns = None
        self.ly_activate = None
        super().__init__(parent)
        self.activation_manager = ActivationManager()
        self.activation_manager.startup_verify_signal.connect(self.handle_startup_verify)
        self.activation_manager.mac_get_success_signal.connect(self.handle_mac_get_success)
        self.activation_manager.manual_activate_signal.connect(self.handle_manual_activate)
        self.activation_manager.revoke_signal.connect(self.handle_revoke)
        self.activation_manager.renew_signal.connect(self.handle_renew)
        self.activation_manager.activation_status_changed.connect(self.activation_status_changed)

    def init_ui(self):
        #### mac ui ####
        self.ly_activate = QVBoxLayout()
        self.ly_mac_btns = QHBoxLayout()
        self.ly_mac_btns.setAlignment(Qt.AlignLeft)
        self.ly_mac_btns.addWidget(QLabel("识 别 码："))

        self.lb_mac = QLabel("获取中...")
        self.btn_copy = QPushButton("复制")
        self.btn_copy.clicked.connect(self.copy_text)
        self.btn_active = QPushButton("激活")
        self.btn_active.setEnabled(False)
        self.btn_renewal = QPushButton("续期")
        self.btn_renewal.setEnabled(False)
        self.btn_revoke = QPushButton("吊销")
        self.btn_revoke.setEnabled(False)
        self.ly_mac_btns.addWidget(self.lb_mac)
        self.ly_mac_btns.addWidget(self.btn_copy)
        self.ly_mac_btns.addWidget(self.btn_active)
        self.ly_mac_btns.addWidget(self.btn_renewal)
        self.ly_mac_btns.addWidget(self.btn_revoke)

        # 秘钥输入框
        self.te_key = QTextEdit()
        self.te_key.setLineWrapMode(QTextEdit.WidgetWidth)
        self.te_key.setPlaceholderText("请输入激活码...")
        # self.te_key.textChanged.connect(self.on_te_key_changed)
        if not self.te_key.toPlainText().strip():
            self.btn_active.setEnabled(False)

        # 激活信号
        self.btn_active.clicked.connect(lambda: self.activate(self.te_key.toPlainText().strip()))
        # 续期信号
        self.btn_renewal.clicked.connect(lambda: self.renewal(self.te_key.toPlainText().strip()))
        # 注销信号
        self.btn_revoke.clicked.connect(self.revoke)

        # 添加控件
        self.ly_activate.addLayout(self.ly_mac_btns)
        self.ly_activate.addWidget(self.te_key)
        # 激活页面
        self.setLayout(self.ly_activate)

    def activate(self, activation_key):
        if not activation_key:
            QMessageBox.warning(self, "提示", "请输入激活码！")
            return

        self.activation_manager.activate(activation_key)

    def renewal(self, activation_key):
        if not activation_key:
            QMessageBox.warning(self, "提示", "请输入激活码！")
            return

        self.activation_manager.renewal(activation_key)

    def revoke(self):
        # 再次确认是否确定吊销
        if QMessageBox.warning(self, "提示", "确定要吊销吗？", QMessageBox.Yes | QMessageBox.No) == QMessageBox.No:
            return
        self.activation_manager.revoke()

    def handle_mac_get_success(self, mac: str):
        """处理获取mac成功"""
        self.lb_mac.setText(mac)
        self.btn_active.setEnabled(True)

    def handle_startup_verify(self, status: bool, msg: str):
        # 验证结果
        if status:
            # 更新按钮状态
            self.btn_active.setEnabled(False)
            self.btn_renewal.setEnabled(True)
            self.btn_revoke.setEnabled(True)
        else:
            # 更新按钮状态
            self.btn_active.setEnabled(True)
            self.btn_renewal.setEnabled(False)
            self.btn_revoke.setEnabled(False)

    def handle_manual_activate(self, status: bool, msg: str):
        """处理手动激活成功"""
        if status:  # 激活成功
            # 更新按钮状态
            self.btn_active.setEnabled(False)
            self.btn_renewal.setEnabled(True)
            self.btn_revoke.setEnabled(True)
            # 提示激活成功
            QMessageBox.information(self, "操作结果", "激活成功")
        else:  # 激活失败
            # 更新按钮状态
            self.btn_active.setEnabled(True)
            self.btn_renewal.setEnabled(False)
            self.btn_revoke.setEnabled(False)
            # 提示激活失败
            QMessageBox.warning(self, "操作结果", f"{msg}")

    def handle_revoke(self, status: bool, msg: str):
        if status:  # 吊销成功
            # 更新按钮状态
            self.btn_active.setEnabled(True)
            self.btn_renewal.setEnabled(False)
            self.btn_revoke.setEnabled(False)
            # 提示吊销成功
            QMessageBox.information(self, "操作结果", "吊销成功！")
        else:  # 吊销失败
            # 提示吊销失败
            QMessageBox.information(self, "操作结果", "吊销失败！")

    def handle_renew(self, status: bool, msg: str):
        if status:  # 激活成功
            # 更新按钮状态
            self.btn_active.setEnabled(False)
            self.btn_renewal.setEnabled(True)
            self.btn_revoke.setEnabled(True)
            # 提示续期成功
            QMessageBox.information(self, "操作结果", "续期成功！")
        else:  # 激活失败
            # 提示续期失败
            QMessageBox.information(self, "操作结果", f"续期失败：{msg}")

    def copy_text(self):
        # 获取剪贴板
        clipboard = QApplication.clipboard()
        # 设置剪贴板文本内容
        clipboard.setText(self.lb_mac.text())
        # 弹出消息框提示复制成功
        QMessageBox.information(self, '信息', '文本已复制到剪贴板', QMessageBox.Ok)


# 创建一个资源监控线程
class ResourceMonitor(QThread):
    """资源监控线程"""
    signal = pyqtSignal(bool)

    def __init__(self, logger, ui_running_center: 'RunningCenterPage'):
        super().__init__()
        self.logger = logger
        self.ui_running_center = ui_running_center

    def run(self):
        while True:
            self.free_resource(self.ui_running_center.has_running_task())
            time.sleep(5)

    def free_resource(self, status: bool):
        if not status:
            self.logger.debug("开始清理浏览器资源")
            ProcessUtils.kill_residual_chrome(os.getpid())
            # chrome_process_manager.clean_all_batch_processes()
            self.logger.debug("已释放浏览器资源")


# ======================== 主窗口（核心布局） ========================
class MainWindow(QMainWindow):
    def __init__(self, is_need_activate: bool = True):
        super().__init__()
        # 是否正在运行，辅助限制不能多开！
        self.is_running = False
        # 运行限制
        # self.running_limit()
        # 激活管理器
        self.activation_manager = ActivationManager(self, constants.APP_NAME, constants.IS_NEED_ACTIVATION)
        self.status_bar = None  # 状态栏
        self.is_need_activate = is_need_activate  # 是否需要激活
        self.app_name = constants.APP_NAME  # 应用名称
        self.version = constants.VERSION
        self.activation_page = None  # 激活页面
        self.config_center_page = None  # 配置配置页面
        self.running_center_page: Optional[RunningCenterPage] = None  # 运行中心页面
        self.log_page: Optional[LogPage] = None  # 日志页面
        self.section = None
        self.view = None
        self.setWindowTitle(f"{self.app_name}V{self.version}")
        self.setGeometry(100, 100, 1000, 700)  # 初始窗口大小
        # self.setMinimumSize(1200, 680)  # 最小窗口尺寸，避免缩放过小
        self.init_ui()  # 初始化UI
        self._last_capacity = self.crm_connection_page.limits.state.value
        self.running_status_timer = QTimer(self)
        self.running_status_timer.timeout.connect(self.refresh_running_status)
        self.running_status_timer.start(1000)
        # self.resource_monitor = ResourceMonitor(LOG, self.running_center_page)
        # self.resource_monitor.start()

    def init_ui(self):
        # 1. 创建中心部件和主布局（水平布局：左导航 + 右内容）
        central_widget = QWidget()
        central_widget.setObjectName("desktopContent")
        self.setWindowFlag(Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        frame = QVBoxLayout(central_widget)
        frame.setContentsMargins(4, 4, 4, 4)
        frame.setSpacing(4)
        central_widget.setMouseTracking(True)
        central_widget.installEventFilter(self)
        main_layout = QHBoxLayout()
        main_layout.setSpacing(0)  # 取消布局间距
        main_layout.setContentsMargins(0, 0, 0, 0)  # 取消内边距
        self.setCentralWidget(central_widget)
        self.set_style()
        # 2. 创建状态栏
        self.init_status_bar()
        # 3. 右侧堆叠窗口（用于切换页面）
        self.stacked_widget = self.create_stacked_widget()
        self.nav_widget = Sidebar()
        self.header = SectionHeader(self.is_need_activate)
        self.nav_widget.requested.connect(self.navigate)
        self.header.requested.connect(self.navigate)
        content = QVBoxLayout()
        content.setSpacing(0)
        content.addWidget(self.header)
        content.addWidget(self.stacked_widget, 1)
        main_layout.addWidget(self.nav_widget)
        main_layout.addLayout(content, 1)
        self.device_header = DeviceHeader(self, self.nav_widget, self.crm_connection_page)
        frame.addWidget(self.device_header)
        frame.addLayout(main_layout, 1)
        # 状态栏与标题栏共用外框留白，底边保留给无边框窗口缩放。
        frame.addWidget(self.status_bar)
        self.navigate("home")
        self.setWindowIcon(QIcon(str(Path(SysPathUtils.get_icon_file_dir(), "xgs.ico"))))

        self.tray = None
        self._exit_requested = False
        if QSystemTrayIcon.isSystemTrayAvailable() and not self.windowIcon().isNull():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            self.tray.setToolTip(self.app_name)
            menu = QMenu(self)
            menu.addAction("打开小怪兽", self.restore_window)
            menu.addAction("退出…", self.request_exit)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self.on_tray_activated)
            self.crm_connection_page.attention.connect(self.notify_connection)
            self.tray.show()
            background = QPushButton("转入后台")
            background.clicked.connect(self.hide)
            self.status_bar.addPermanentWidget(background)

    def notify_connection(self, text):
        if self.tray and not self.isVisible():
            self.tray.showMessage("小怪兽 · 请检查 CRM 连接", text, QSystemTrayIcon.Warning)

    def restore_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.restore_window()

    def request_exit(self):
        """从托盘明确退出，绕过窗口关闭时的默认收至托盘行为。"""
        self._exit_requested = True
        try:
            if self.close():
                QApplication.quit()
        finally:
            self._exit_requested = False

    def closeEvent(self, event):
        from src.frame.services.settings_service import SettingsService
        preferences = SettingsService().window_preferences()
        if self.tray and preferences.get("minimize_to_tray", True) and not self._exit_requested:
            event.ignore()
            self.hide()
            return
        worker = self.crm_connection_page.worker
        if (worker and worker.isRunning()) or has_running_task():
            self.restore_window()
            box = QMessageBox(self)
            box.setWindowTitle("退出小怪兽")
            detail = (f"当前有 {len(worker.active)} 项 CRM 任务、{len(worker.local_active)} 个纳管本地批次。"
                      if worker and worker.isRunning() else "本地任务正在运行。")
            box.setText(detail + "退出将停止接单并中断运行中的任务。")
            cancel = box.addButton("返回", QMessageBox.RejectRole)
            background = box.addButton("转入后台", QMessageBox.ActionRole) if self.tray else None
            quit_button = box.addButton("确认退出", QMessageBox.DestructiveRole)
            box.setDefaultButton(cancel)
            box.exec_()
            if box.clickedButton() != quit_button:
                self._exit_requested = False
                event.ignore()
                if background and box.clickedButton() == background:
                    self.hide()
                return
        if self.tray:
            self.tray.hide()
        self._exit_requested = False
        super().closeEvent(event)

    def running_limit(self, key="com.ptzhs.xgs2026"):
        shared_memory = QSharedMemory(self)
        shared_memory.setKey(key)
        self.is_running = self._is_program_running(shared_memory)

        if not self.is_running:
            shared_memory.attach()
            shared_memory.create(1)
            semaphore = QSystemSemaphore(shared_memory.key() + '-semaphore', 1)
            semaphore.acquire()
        else:
            QMessageBox.warning(None, '警告', '程序正在运行！')
            sys.exit(1)

    def _is_program_running(self, shared_memory):
        shared_memory.attach()
        return shared_memory.size() != 0

    # def init_status_bar(self):
    #     """初始化状态栏（显示激活状态和剩余时间）"""
    #     self.status_bar = QStatusBar()
    #     self.setStatusBar(self.status_bar)
    #     # 状态栏样式优化
    #     # self.status_bar.setStyleSheet("QStatusBar { background-color: #f0f0f0; font-size: 12px; }")
    #     # 初始显示
    #     if not self.is_need_activate:
    #         self.status_bar.showMessage("激活状态：永久激活版", 0)
    #     else:
    #         self.status_bar.showMessage("激活状态：未激活", 0)  # 0表示永久显示

    def init_status_bar_bak(self):
        """初始化状态栏：实现左右对齐+图层效果"""
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)

        # 1. 状态栏基础样式

        # 2. 左侧标签：激活状态（左对齐）
        self.left_label = QLabel("激活状态：未激活")
        self.left_label.setAlignment(Qt.AlignLeft)
        # 设置文字颜色：未激活红色，激活绿色
        self.left_label.setStyleSheet("color: #FF4444; font-weight: bold;")
        self.status_bar.addWidget(self.left_label)  # 添加到左侧

        # 3. 右侧标签：剩余时间（右对齐）
        self.right_label = QLabel("剩余时间：--")
        self.right_label.setAlignment(Qt.AlignRight)
        self.right_label.setStyleSheet("color: #333333;")
        # addPermanentWidget：永久固定在右侧，不受窗口缩放影响
        self.status_bar.addPermanentWidget(self.right_label)

        # 4. 图层演示：添加一个悬浮提示标签（层级更高）
        self.layer_label = QLabel(" ✨ 高级版功能已解锁 ")
        self.layer_label.setStyleSheet("""
            background-color: #4CAF50;
            color: white;
            border-radius: 8px;
            padding: 2px 8px;
        """)
        self.layer_label.setAlignment(Qt.AlignCenter)
        # 添加到状态栏，默认层级较低
        self.status_bar.addWidget(self.layer_label)
        # 提升层级：让这个标签显示在最上方（覆盖其他控件）
        self.layer_label.raise_()
        # 初始隐藏，激活后显示
        self.layer_label.setVisible(False)

    def init_status_bar(self):
        """初始化状态栏：实现左右对齐+图层效果+运行状态指示灯"""
        self.status_bar = QStatusBar()

        # 2. 左侧容器：激活状态 + 运行指示灯
        left_container = QWidget()
        left_layout = QHBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        # 2.1 激活状态标签
        self.left_label = QLabel("激活状态：未激活" if self.is_need_activate else "无需激活")
        self.left_label.setAlignment(Qt.AlignLeft)
        if self.is_need_activate:
            set_tone(self.left_label, "error")

        # 2.2 运行状态指示灯（圆形）
        self.running_indicator = QWidget()
        self.running_indicator.setFixedSize(8, 8)

        # 2.3 运行状态文字说明
        self.running_label = QLabel("状态：待机")
        self.update_running_indicator(False)

        # 添加到左侧容器
        left_layout.addWidget(self.left_label)
        self.left_label.setVisible(self.is_need_activate)
        left_layout.addWidget(self.running_indicator)
        left_layout.addWidget(self.running_label)
        self.status_bar.addWidget(left_container)

        # 3. 右侧标签：剩余时间（右对齐）
        self.right_label = QLabel("剩余时间：--")
        self.right_label.setAlignment(Qt.AlignRight)
        self.status_bar.addPermanentWidget(self.right_label)
        self.right_label.setVisible(self.is_need_activate)

        # 4. 图层演示：添加一个悬浮提示标签（层级更高）
        self.layer_label = QLabel("高级版功能已解锁")
        set_tone(self.layer_label, "success")
        self.layer_label.setAlignment(Qt.AlignCenter)
        self.status_bar.addWidget(self.layer_label)
        self.layer_label.raise_()
        self.layer_label.setVisible(False)

    # @pyqtSlot(bool)
    def update_running_indicator(self, is_running: bool):
        color = SUCCESS if is_running else MUTED
        self.running_indicator.setStyleSheet(f"background: {color}; border-radius: 4px;")
        self.running_label.setText("状态：运行中" if is_running else "状态：待机")
        set_tone(self.running_label, "success" if is_running else "")

    def refresh_capacity(self):
        limit = self.crm_connection_page.limits.state.value
        config = self.config_center_page.settings
        if self._last_capacity != limit:
            self._last_capacity = limit
            quick = config.tab_quick_create
            if quick._has_source() and not quick.submitting and not quick.last_batch_id:
                quick._invalidate_review()
        if config.tab_data_dict_page and config.tab_data_dict_page.isVisible():
            config.tab_data_dict_page.refresh_capacity()

    def refresh_running_status(self):
        self.refresh_capacity()
        worker = self.crm_connection_page.worker
        self.update_running_indicator(has_running_task() or bool(worker and (worker.active or worker.local_active)))
        if self.dashboard.isVisible():
            self.dashboard.refresh_status()

    def on_activation_status_changed(self, is_activated, remaining_text):
        """激活状态变化时更新UI"""
        if not self.is_need_activate:
            return
        # 更新状态栏
        # suffix = "请联系管理员VX：glowing3925"
        # status_text = f"激活状态：{'已激活' if is_activated else '未激活'} | {remaining_text}"
        # self.status_bar.showMessage(status_text, 0)

        # 1. 更新左侧激活状态标签
        if is_activated:
            self.left_label.setText("激活状态：已激活")
            set_tone(self.left_label, "success")
            self.layer_label.setVisible(True)  # 显示图层提示标签
        else:
            self.left_label.setText(f"激活状态：未激活")
            set_tone(self.left_label, "error")
            self.layer_label.setVisible(False)  # 隐藏图层提示标签

        # 2. 更新右侧剩余时间标签
        if is_activated:
            self.right_label.setText(f"剩余时间：{remaining_text}" if self.is_need_activate else "")
        else:
            self.right_label.setText("剩余时间：--")

    def eventFilter(self, watched, event):
        if (event.type() in (QEvent.MouseMove, QEvent.MouseButtonPress) and watched is self.centralWidget()
                and not self.isMaximized()):
            pos = event.pos()
            edge = Qt.Edges()
            if pos.x() < 4:
                edge |= Qt.LeftEdge
            elif pos.x() >= watched.width()-4:
                edge |= Qt.RightEdge
            if pos.y() < 4:
                edge |= Qt.TopEdge
            elif pos.y() >= watched.height()-4:
                edge |= Qt.BottomEdge
            if edge:
                cursor = Qt.SizeHorCursor if edge in (Qt.LeftEdge, Qt.RightEdge) else Qt.SizeVerCursor
                if edge in (Qt.TopEdge | Qt.LeftEdge, Qt.RightEdge | Qt.BottomEdge):
                    cursor = Qt.SizeFDiagCursor
                elif edge in (Qt.TopEdge | Qt.RightEdge, Qt.LeftEdge | Qt.BottomEdge):
                    cursor = Qt.SizeBDiagCursor
                watched.setCursor(cursor)
                if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                    return self.windowHandle().startSystemResize(edge)
            else:
                watched.unsetCursor()
        # 隐藏旧标签栏后，QTabWidget 仍处理 Ctrl+Tab。只在当前导航分组内切换。
        if (event.type() == QEvent.KeyPress and event.modifiers() & Qt.ControlModifier
                and event.key() in (Qt.Key_Tab, Qt.Key_Backtab)):
            views = [key for section, key in self.header.buttons if section == self.section]
            if self.view in views:
                reverse = event.key() == Qt.Key_Backtab or event.modifiers() & Qt.ShiftModifier
                index = (views.index(self.view) + (-1 if reverse else 1)) % len(views)
                self.navigate(self.section, views[index])
            return True
        return super().eventFilter(watched, event)

    def navigate(self, section, view=None):
        if section == "local" and view == "timeouts":
            self.navigate("local", "feedback")
            feedback = self.running_center_page.running_center_widget.feedback_page
            feedback.locate("")
            feedback.status.setCurrentIndex(feedback.status.findData("__timeout__"))
            return
        choices = SUBPAGES.get(section)
        view = view or (choices[0][0] if choices else section)
        if section == "crm":
            target = self.crm_connection_page
            pages = {"device": target.setup_page, "overview": target.overview_page, "history": target.history_page,
                     "deliveries": target.deliveries}
            if view in pages:
                target.tabs.setCurrentWidget(pages[view])
        elif section == "home":
            target = self.dashboard
        elif section == "logs":
            target = self.log_page
            target.log_page.follow()
        elif section == "local" and view in ("batches", "feedback"):
            self._ensure_running_center()
            target = self.running_center_page
            center = target.running_center_widget
            center.tab_widget.setCurrentWidget(center.feedback_page if view == "feedback"
                                               else center.tab_execute_task)
        elif view == "activation" and self.is_need_activate:
            target = self.activation_page
        else:
            target = self.config_center_page
            target.settings.show_view(view)

        self.section, self.view = section, view
        self.header.select(section, view)
        self.nav_widget.buttons[section].setChecked(True)
        self.stacked_widget.setCurrentWidget(target)

    def _running_view_changed(self, index):
        # 批次表内的「执行反馈」也会切换子页。
        if self.stacked_widget.currentWidget() is self.running_center_page:
            center = self.running_center_page.running_center_widget
            self.view = "feedback" if center.tab_widget.widget(index) is center.feedback_page else "batches"
            self.header.select("local", self.view)

    def refresh_local_templates(self):
        settings = self.config_center_page.settings
        settings.tab_quick_create.refresh_templates()
        if settings.tab_create_task:
            settings.tab_create_task.async_refresh_table()

    def view_local_copies(self, ids):
        settings = self.config_center_page.settings
        self.navigate("templates")
        settings.tab_create_task.show_copies(ids)

    def create_stacked_widget(self):
        """创建右侧堆叠窗口（存放所有业务页面）"""
        stacked_widget = QStackedWidget()
        self.crm_connection_page = CrmConnectionPage(self.version)
        self.crm_connection_page.open_local.connect(lambda: self.navigate("local", "batches"))
        self.dashboard = Dashboard(self.crm_connection_page)
        self.dashboard.requested.connect(self.navigate)
        self.dashboard.batch_requested.connect(self.open_task_batch)
        stacked_widget.addWidget(self.dashboard)

        self.config_center_page = ConfigCenterPage()
        self.config_center_page.settings.create_requested.connect(self.use_template)
        self.config_center_page.settings.tab_widget.tabBar().hide()
        self.config_center_page.settings.tab_widget.installEventFilter(self)
        self.config_center_page.batch_open_requested.connect(self.open_task_batch)
        self.log_page = LogPage()

        self.activation_page = ActivationPage()
        self.activation_page.activation_status_changed.connect(self.on_activation_status_changed)

        # 添加到堆叠窗口
        stacked_widget.addWidget(self.config_center_page)
        stacked_widget.addWidget(self.log_page)
        stacked_widget.addWidget(self.crm_connection_page)
        self.crm_connection_page.deliveries.changed.connect(self.refresh_local_templates)
        self.crm_connection_page.deliveries.view_copies.connect(self.view_local_copies)
        QApplication.instance().aboutToQuit.connect(self.crm_connection_page.shutdown)

        stacked_widget.addWidget(self.activation_page)

        # 绑定页面消息信号（示例：页面向主窗口发送消息）
        self.config_center_page.message_signal.connect(self.show_message)
        self.activation_page.message_signal.connect(self.show_message)

        return stacked_widget

    def _ensure_running_center(self):
        if self.running_center_page is None:
            page = RunningCenterPage()
            page.message_signal.connect(self.show_message)
            tabs = page.running_center_widget.tab_widget
            tabs.tabBar().hide()
            tabs.installEventFilter(self)
            tabs.currentChanged.connect(self._running_view_changed)
            self.stacked_widget.addWidget(page)
            self.running_center_page = page
            local = page.running_center_widget.tab_execute_task
            for mode in (local.full_automation_task_page, local.semi_automation_task_page):
                mode.tbl_task_batch.detail_panel.log_requested.connect(self.open_account_log)

    def open_account_log(self, task_id):
        self.navigate("logs")
        self.log_page.log_page.locate(task_id)

    def use_template(self, template_id):
        quick = self.config_center_page.settings.tab_quick_create
        quick.refresh_templates()
        index = quick.templates.findData(template_id)
        if index < 0:
            QMessageBox.information(self, "使用模板", "请先启用模板。归档项目需在快速创建中勾选「显示已归档项目」。")
            return
        quick.templates.setCurrentIndex(index)
        if quick.templates.currentData() == template_id:
            self.navigate("local", "quick")

    def open_task_batch(self, batch_id):
        try:
            batch = db.task_batch_dao.get_by_id(batch_id)
        except Exception as exc:
            QMessageBox.warning(self, "无法打开批次", str(exc))
            return
        if not batch:
            QMessageBox.warning(self, "批次不可用", f"批次 ID {batch_id} 已不存在。")
            return
        self.navigate("local", "batches")
        running = self.running_center_page.running_center_widget.tab_execute_task
        page = (running.semi_automation_task_page if batch["run_mode"] == 2
                else running.full_automation_task_page)
        running.tab_widget.setCurrentWidget(page)
        page.tbl_task_batch.show_batch(batch["id"], batch["batch_no"])

    def show_message(self, msg_type, msg_content):
        """统一处理页面发送的消息（示例：后续可扩展为弹窗/日志栏）"""
        print(f"[{msg_type.upper()}] {msg_content}")

    def set_style(self):
        families = {
            "win32": "Microsoft YaHei UI",
            "darwin": "PingFang SC",
            "linux": "Sans Serif",
        }
        font = QFont(families.get(sys.platform, "Sans Serif"))
        font.setPixelSize(14)
        if sys.platform == "win32":
            # Keep glyph advances fractional at non-integer screen scales.
            font.setHintingPreference(QFont.PreferNoHinting)
            font.setStyleStrategy(QFont.PreferAntialias)
        QApplication.setFont(font)
        use_theme(self, NAVIGATION)


def qt_message_handler(msg_type, context, msg):
    LOG.info(f"Qt日志[{msg_type}]: {msg} (文件:{context.file}, 行:{context.line})")

def claim_workspace(path):
    """持锁者才可迁移或判定中断。另一进程仅更新窗口唤起标记。"""
    from PyQt5.QtCore import QLockFile

    path = Path(path).resolve()
    path.parent.mkdir(exist_ok=True, parents=True)
    lock = QLockFile(str(path) + ".instance.lock")
    lock.setStaleLockTime(0)
    marker = path.with_suffix(".show")
    if not lock.tryLock(0):
        if lock.error() != QLockFile.LockFailedError:
            raise RuntimeError("无法取得数据目录锁，请检查目录权限")
        marker.touch()
        return None
    return lock, marker, marker.stat().st_mtime_ns if marker.exists() else None


def watch_workspace(workspace, window):
    lock, marker, stamp = workspace
    timer = QTimer(window)

    def restore_existing():
        nonlocal stamp
        try:
            current = marker.stat().st_mtime_ns
        except OSError:
            return
        if stamp != current:
            stamp = current
            window.restore_window()

    timer.timeout.connect(restore_existing)
    timer.start(750)
    return timer


def configure_display():
    """在创建 QApplication 前保留 Windows 的 125%、150% 等分数缩放。"""
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)


# ======================== 程序入口 ========================
if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--release-smoke":
        from src.frame.services.release_smoke import run
        sys.exit(run(sys.argv[2]))
    try:
        atexit.register(release)
        configure_display()
        qInstallMessageHandler(qt_message_handler)  # 安装日志处理器
        app = QApplication([])
        app.setStyle(QStyleFactory.create("Fusion"))  # 统一跨平台样式
        try:
            from src.frame.dao.base_db import DB_FILE_PATH
            workspace = claim_workspace(DB_FILE_PATH)
            if workspace is None:
                sys.exit(0)
            db.init_database()
            from src.frame.services.local_schedule import detect_interruption
            from src.frame.services.crm_agent import DeviceProfile
            from src.frame.services.crm_desktop import saved_identity
            profile = DeviceProfile(Path(SysPathUtils.get_data_file_dir()) / "crm_device.bin")
            detect_interruption(db, saved_identity(profile))
        except Exception as exc:
            LOG.exception("数据库初始化失败")
            QMessageBox.critical(None, "数据库初始化失败", f"已停止启动，请检查数据库和备份目录。\n{exc}")
            sys.exit(1)
        from src.frame.services.diagnostic_history import History
        from src.frame.common.qt_log_redirector import log_dir
        history = qt_logger.history = History(log_dir)

        def close_history():
            qt_logger.history = None
            history.close()

        atexit.register(close_history)
        win = MainWindow(constants.IS_NEED_ACTIVATION)
        workspace_timer = watch_workspace(workspace, win)
        if "--startup" in sys.argv and win.tray:
            win.tray.showMessage("小怪兽已启动", "正在后台运行，待恢复的本地批次仍需确认。")
        else:
            win.show()
        sys.exit(app.exec_())
    except Exception as e:
        LOG.exception("应用异常退出：")
    finally:
        # 释放资源
        pass
