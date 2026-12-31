# 小怪兽 3.0 第五阶段修复与第六、七阶段开发记录

本版继续使用 PyQt5。页面复用现有调度、模板、反馈和设备服务，增加共用的行下展开控件。已完成源码、编译版和 Windows 目录包隔离自检，实机签收仍有待办。需求以最新交接决策为准，设备绑定和人员授权分开，小怪兽端沿用设备身份。

## 对照实机截图的改动

| 页面 | 本轮可验证的变化 | 回查入口 |
| --- | --- | --- |
| 工作台 | 本地批次显示模板、文件、原表范围和时间。反馈超时可跳转筛选。CRM 记录可定位至托管详情 | src/ui/ui_dashboard.py |
| 本地任务 | 收拢低频操作，压缩筛选和页脚。行下展开账号明细，刷新保持当前行、勾选与滚动位置。可定位本轮日志 | src/ui/running_center/ui_task_batch.py、ui_roster.py |
| CRM 托管 | 行下展开单条任务的进度与异常，区分连接、同步和空数据。保留原单条暂停、继续、停止与设备权限 | src/ui/ui_crm_connection.py |
| 模板与流程 | 使用已有模板进入创建，处理未保存的参数修改，首屏减少低频字段 | src/ui/config_center/ui_template_manager.py |
| 组件与节点 | 版本数量、展开指示和引用信息分层展示。首次登记可同时创建节点 | src/ui/config_center/ |
| 项目管理 | 按启用或已归档筛选，列表可查关联模板数 | src/frame/dao/project_dao.py |
| 运行日志 | 实时与历史分开。支持级别、关键词、暂停滚动、行下详情和任务实例定位 | src/ui/running_center/ui_log.py |
| 系统设置 | 可调反馈提醒阈值、登录启动、关闭至托盘。启动项写入失败回滚并提示 | src/frame/services/window_startup.py、src/ui/config_center/ui_global_settings.py |

## 执行和恢复规则

- 本地单账号停止按任务实例匹配。运行中的批次可为已停止账号排队重跑，等待调度、登录间隔和可用名额，允许取消等待。重跑前核对 Excel 原行账号，保留原执行历史。同批其他账号继续运行。已结束批次保留单批失败重试，不提供整组重试。
- 重跑队列存于当前进程，异常重启不会静默重放。原有本地未启动批次仍需人工确认。Windows 启动项按当前用户设置，显式开启才写入。点击 × 默认收至可用的托盘，托盘菜单另有真正退出入口。
- 反馈从进入学习监控节点起计时。收到反馈后按最新有效采集时间计算，阈值默认 20 分钟。工作台、列表、账号明细和反馈页共用判定逻辑。提醒不会改变任务结果。
- 客户端 SQLite 迁移按已有第 17 版之后依次追加第 18 版监控字段、第 19 版账号历史。升级测试仅使用临时库。

## 日志边界与跨端协议

- 本机日志先按常见敏感字段脱敏，再进入结构化历史。日志目录中的 desktop.jsonl 以 2 MiB 为一卷，保留当前卷和 3 份轮换记录。界面一次最多读最近 2,000 条匹配记录。旧日志、丢失的记录及未标记轮次的记录无法准确回溯。自由文本仍需组件自身避免输出敏感数据。
- CRM 在任务详情的「执行过程与控制指令」中按轮次请求。人员需同时拥有 execution.view 和 execution.control 且处于该任务的数据范围内。设备通过心跳领取，独立工作线程按服务地址、安装标识、设备、任务和轮次定位。本地任务不会被选择。
- 仅传最近 40 条的时间、级别、执行环节、故障类别。类别按模块与报错特征归纳，无法定位的归入通用执行记录。CRM 再校验字段白名单。原文、堆栈与账号不传。组件 self.feedback.progress 等业务反馈接口保持原样。
- CRM 使用 DATA_DIR/execution-diagnostics 每设备一个临时文件，部署时各进程需共享同一数据目录。请求仅发起人可读，30 秒失效，读完清理，过期文件在下次访问清理。并发查看其他轮次时提示稍后重试。未升级的设备不会响应。设备离线、无留存、响应超时均不改变任务、台账或异常确认。
- 双端代码需配套更新。CRM 入口见 crm/automation_api.py、crm/execution_diagnostics.py 与 frontend/src/ExecutionTaskDrawer.vue。设备端见 src/frame/services/remote_diagnostics.py 和 crm_agent.py。此次诊断未增加 CRM 数据库表。

## 本轮修复与回归

- 工作台按本地、托管、预留显示容量和进度。多批任务显示各自的原表范围，列表保留创建顺序。紧凑窗口收起组件编号，优先展示引用数量和固定行操作。
- Excel 复制对选区内的账号和密码变化分行提示。密钥由当前 Windows 用户的 DPAPI 保护，任务记录不保存 Excel 密码。跨用户迁移或旧批次缺少校验值时提示无法核对密码。表尾新增行数按工作表行数差提示，可能含空白或带格式的行，不计作报名人数。
- 主动停止的账号和执行失败分开统计。可按账号重新排队，失败重试保留在单批内，可回查原轮次。工作台、批次和明细联动超时筛选。托管页用 point.text 展示平台反馈，读取故障单独显示，展开时刷新详情。
- 常规记录与诊断上下文分开。按执行实例保留最近 12 条调试记录，异常后最多再留 12 条或 30 秒，实例缓存上限 128。异常发生前的缓存属于进程内数据，强制退出可能丢失。远程取日志继续使用字段白名单。

## RC3 验证记录

1. 小怪兽 web_automation_framework 环境下，禁用第三方 pytest 插件自动加载，指定本地 MONSTER_SMOKE_BROWSER、QT_QPA_PLATFORM=offscreen 和独立短临时路径。运行 python -B -m pytest -q，先列 test/test_workspace.py 再列其余 test/test_*.py。270 项通过。未运行有外部副作用的编号脚本。pyreadline3 偶在退出时提示清理控制台句柄失败，完整回归退出码 0。
2. Windows Qt 使用 QT_QPA_PLATFORM=windows、QT_SCALE_FACTOR 分别取 1、1.25、1.5，设置 XGS_WORKSPACE_SCREENSHOTS。执行 python -B -m pytest -q test/test_workspace.py test/test_desktop_runtime.py test/test_crm_desk.py。窗口使用 WA_DontShowOnScreen。各档截图按逻辑宽度保存。最终每档 22 项均通过，三个进程退出码均为 0。RC2 在关闭带展开详情的窗口后曾异常退出。定位为 Qt 销毁面板后模型发出重置信号，已对共享行下详情控件增加销毁检查。CRM 测试主动销毁窗口并处理延迟删除。RC3 修复后复测通过，勿使用早期候选包。100% 档仍有 pyreadline3 的控制台清理提示。
3. CRM 指定 CRM_MONSTER_PYTHON 和 CRM_MONSTER_REPO，在 .venv 运行 python -B -m pytest -q tests/test_automation_dispatch.py tests/test_automation_management.py tests/test_automation_recovery.py tests/test_template_delivery.py，31 项通过。包含双客户端 HTTP、模板探针、0077 升级、回执和脱敏日志跨进程测试。使用独立临时目录。
4. 前一轮已运行 npm.cmd --prefix frontend run build 以及 python -B tests/execution_ui.py，构建有 Vite 大分块提示。本轮 CRM 追加跨进程测试，未修改前端。没有连接生产环境或真实学习平台。
5. python -B release_build.py --version 3.0.0-rc3 --bundle onedir 已通过。源码与编译版各 121 项构建检查，不与全量回归累加。冻结程序通过配置中心、离线浏览器任务、运行中热加载、快照统计和资源释放自检。客户端数据库版本 19，未开启激活。候选目录需整体保留。
   - 本地目录 `dist/小怪兽V3.0.0-rc3-candidate-20261231-122503-087706/`
   - 本地报告 `tmp/release-builds/20261231-122503-087706/build-result.json`
   - EXE SHA-256 `3a8d948f1e7138fed6e4e39de4cdf4e19aab65752dde0b4dc70bfada52dc9de9`

## RC4 设备容量与同步

工作台和常用设置共用设备容量弹窗。操作与兼容规则见 [设备总容量](settings-template-management.md#设备总容量)。本机服务为 src/frame/services/device_capacity.py，CRM 迁移为 0079_device_capacity。原来已绑定且没有本地配置的设备升级后首次同步之前仍可能显示 1 / 1。原设备明确配置为 1 时，不自动调高。CRM 侧需升级到配套版本，旧版只能单向下发。

- 客户端沿用上方 pytest 全量命令，277 项通过。包含运行中降容、名单复核期间降容、等待项释放、在途修改、断网重启、未绑定保存及两个 UI 入口。
- CRM 沿用上方四个测试文件并添加 tests/test_restore_admin.py::test_restore_version_matches_migration_head，共 34 项通过。0078 到 0079 升级保留原容量 27。MySQL 离线检查两条新增列 SQL 和现有授权，未连接 MySQL 实例。
- CRM 的 npm.cmd --prefix frontend run build 和 python -B tests/execution_ui.py 通过。无头 Edge 使用临时数据验证管理端改为 18、模拟设备改回 1 后设置表单重新读取。Vite 大分块提示仍在。
- python -B release_build.py --version 3.0.0-rc4 --bundle onedir 构建及冻结自检通过。构建内源码及编译版各 121 项，数据库版本 19。目录包内的 EXE 已核对 SHA-256。
   - 目录 `dist/小怪兽V3.0.0-rc4-candidate-20261231-134702-852994/`
   - 报告 `tmp/release-builds/20261231-134702-852994/build-result.json`
   - EXE SHA-256 `dfedef58523f6897dec8ac7de9897b507d249ea73d69f3af9b0f2102f7191f86`

- Windows Qt 分别按 100%、125%、150% 运行前述三个界面测试文件，每档 23 项通过且进程退出码 0。150% 档结束后有 pyreadline3 控制台句柄清理提示。

## RC4 构建后的本地任务页调整

本节对应源码，前述 RC4 目录包未包含本轮改动。保留原生 Windows 窗框和现有侧栏。

- 全自动、半自动、定时任务与执行反馈共用一排标签。单批直接显示账号或人数、原表行、状态、进度与可用操作，多批按组展示，账号详情在行下展开。定时任务仍沿用原有功能。
- 全自动和半自动页将「释放资源」改成按需显示的「关闭保留窗口」。确认时复核运行实例，防止关闭新任务。「重置状态」会清空统计，且不适用于 Excel 批次，因此移除常驻入口。保留单批失败重试、复制创建及异常恢复。
- Windows 采用 Qt 分数缩放，按常规和加粗字体的实际尺寸为标签留白。依次选中四个标签，检查文字、边界、截图像素尺寸和 Qt 实际缩放倍数。

本轮源码回归使用临时目录、离屏 Qt 和本地 Chromium，先运行 test/test_workspace.py，再运行其余 test/test_*.py。279 项通过，记录在 `tmp/cards-qa-20261231-145544-820/pytest.log`。

Windows Qt 在 100%、125%、150%、175%、200% 分别运行 test/test_local_cards.py。150% 加测工作台、账号展开和超时、完整工作区及 CRM 托管，共 13 项通过，其他各档 2 项通过。原图与日志在 `tmp/cards-dpi-<倍率>/`，其中 150% 的整页截图为 `tmp/cards-dpi-1.5/local-cards-native.png`。使用 Qt 环境变量指定倍率，尚未验证不同缩放显示器之间拖动窗口。

## 待最终验收

逐项证据与复测步骤见 [36 项验收记录](3.0-验收记录.md)。仍需独立 Windows 测试机、可控断网与重启、真实系统托盘和配套测试设备。未对日常 Windows 注册表写入启动项，未在真实业务库、生产 MySQL 上验证，未发布。双端保留未提交改动，全部验收完成前不提交或推送。
