# 第七阶段 发布验证及回退说明

## 授权与升级

在“设置 → 软件激活”中输入一次性激活码。首次激活必须联网。更换 EXE 时先退出小怪兽，保留原安装目录和整个 data 目录。授权文件 `data/software-license.bin` 由 Windows 当前用户保护，不可复制到另一台电脑或另一个用户。不要打包个人 data、旧授权模块、私钥或后台凭据。换机、更换 Windows 用户或损坏绑定文件时联系管理员解绑并补发新码。续费不用重新安装或换码。

客户版首次启动和运行期间会验证授权。到期或离线满 24 小时立即停止派发，当前操作共用 5 分钟收尾，验证到已解绑则立即终止。收尾时可点“联网验证”。到达截止后需手动重启批次，先核对外部系统里结果不确定的操作。

通用回归使用源码默认设置，随后用实际版本开关运行编译版及冻结版自检。客户版自检只在隔离测试入口用模拟签发服务验证未激活拦截、激活和重启校验，不接入真实 CRM。在客户版构建前将 `$env:XGS_SMOKE_CUTOFF = "1"` 可追加一次完整的 300 秒模拟任务收尾测试，结果见 frozen-smoke.json 的 cutoff。发包前核对报告的 edition、activation、ok 和 SHA-256。

## 构建完整发布包和主程序更新

### 在 PyCharm 中选择环境

使用项目的 `web_automation_framework` 解释器，打开根目录的 `release_build.py`。在 `main()` 中修改 `--version`、`--edition`、`--environment` 的默认值，保存后直接运行。默认生成本地测试客户版。只切换环境时，修改 `--environment` 的默认值即可。

首次配置或更换服务时，在同一文件的 `LICENSE_CONFIG` 中填写对应环境的地址和公钥。

| 环境 | 授权服务 `url` | 打包公钥 `public_key` | 使用范围 |
| --- | --- | --- | --- |
| `local` | `http://127.0.0.1:5080` | 本地 CRM 的打包公钥 | 本机测试，授权服务和小怪兽在同一台电脑运行 |
| `production` | 正式 HTTPS 根地址，不加 `/api/v1` | 正式 CRM 的打包公钥 | 正式客户版，缺少配置时构建停止 |

管理员在对应环境的「软件服务 → 软件授权管理 → 打包公钥」复制公钥。签名密钥未更换时无需每次复制。不要填写激活码、私钥或 CRM 字段密钥。本地只接受回环地址，包括 `127.0.0.1`、`localhost` 和 `[::1]`。本地授权保存在 `data/software-license-local.bin`，与正式授权分开。本地测试包只限本机，不能发给客户。

客户版只嵌入选定环境的地址、公钥和环境标识，修改配置后须重新构建。旧环境变量 `XGS_LICENSE_URL` 和 `XGS_LICENSE_PUBLIC_KEY` 已不参与打包，即使保留在 PyCharm 或终端中也不会覆盖字典配置。

### 命令行示例

```powershell
# 使用脚本选定的环境和 main() 中的默认版本号
python release_build.py

# 本机测试，生成完整运行目录
python release_build.py --edition customer --environment local --version 2.1.8 --bundle onefile

# 正式发包，先填好 production 的地址和公钥
python release_build.py --edition customer --environment production --version 2.1.8
python release_build.py --edition customer --environment production --version 2.1.8 --update-only

# 内部免激活版，无需设置授权地址和公钥
python release_build.py --edition internal --version 2.1.8 --bundle onedir
```

主界面左上角和窗口标题使用同一个名称。源码直接启动和本地授权测试包显示「小怪兽Test」，正式客户版和内部版随打包版本显示，例如「小怪兽V2.1.8」。

`onefile` 和 `onedir` 默认都交付完整运行目录，包含 EXE、`Chrome/`、`conf/`、`data/` 和图标。`onedir` 还包含冻结运行依赖目录 `_internal/`。业务插件和对应依赖按订阅单独交付。

给已有单文件版安装的客户制作仅含 EXE 的更新包时，增加 `--update-only`。可用 `--exe-name "客户当前的文件名.exe"` 沿用原有文件名和快捷方式。`release_build.py` 默认文件名为 `小怪兽V<版本>.exe`，文件名随 `--version` 更新。重复指定版本类型或使用旧参数 `--activate` 会停止构建。客户版只携带验签公钥，禁止使用测试地址、公钥或内部版替代正式客户包。

`release_build.py` 是小怪兽的唯一打包入口。构建脚本在 `tmp/release-builds/` 下生成独立工作区，不替换项目中的旧 .pyd 文件、常量文件或既有 dist 发布包。

构建依次进行纯源码回归、五个受保护模块的 Cython 重编译、编译后回归、真实本地浏览器自检、PyInstaller 构建、归档检查和 EXE 自检。测试所需的课程插件样本位于独立测试目录。归档检查验证五个模块均为 `.pyd`，并检查源码和业务插件的排除规则。冻结程序自检使用仅包含 Windows 系统目录的 PATH。

构建成功后，交付目录位于 `dist/小怪兽V<版本>-<customer-local、customer-production 或 internal>-candidate-<时间戳>/`。终端会打印 `tmp/release-builds/<编号>/build-result.json` 的位置，`ok: true` 表示构建和完整自检通过。使用 `--skip-browser` 时，产物只留在内部工作目录。

单文件版和目录版的构建报告 `build-result.json`、冻结自检报告 `frozen-smoke.json` 均存放于 `tmp/release-builds/<编号>/`。发布说明可在仓库的 `docs/` 查阅。

## 首次部署与日常更新

首次部署时，保留完整交付目录，再将客户已订阅的 `components/`、`components_deps/` 放在 EXE 同级。业务插件和对应依赖按订阅单独交付。Chrome、模型等基础资源升级时发对应资源更新。

日常更新时，客户先退出原程序，将新 EXE 以原文件名替换到安装目录，再用原快捷方式启动。同级 `data/`、`conf/`、`Chrome/` 和订阅目录继续由原安装使用。

## 配置库升级

第七阶段数据库版本为 4。新增的批次写入协议用于防止旧程序忽略快照配置并执行批次。新版连接会注册协议函数，旧程序或旧的独立 SQLite 编辑工具修改批次时可能收到 monster_snapshot_writer 函数不存在的异常。此时应使用支持快照的新程序或与旧版本匹配的数据库备份。

正式切换时：

1. 退出所有访问原配置库的程序，保留原应用及用户文件。
2. 在候选版独立目录中，将原配置库复制到 data/frame_config.db。若有未合并的 WAL 或事务文件，应先正常关闭程序并使用 SQLite 一致性备份。
3. 启动候选版，程序检查数据库版本，在升级前生成带时间戳的 SQLite 备份。
4. 核对模板、全局设置、批次、流程布局。旧版批次未保存完整快照，需要在运行中心确认转换；全局参数原值保留，缺失的模板及节点部分来自当前配置。
5. 在测试账号、测试文件和非正式业务环境中进行一次小范围实际业务验收后，再根据实际需要扩大使用范围。

## 回退

- 保留已经升级的数据库及同目录的关联事务文件，避免回退时丢失升级后创建的批次和流程。
- 退出应用，从 data/backups 中选取与要恢复版本对应的升级前备份，复制到单独目录的 data/frame_config.db，再运行对应版本。
- 回到第六阶段可以使用版本 3 的一致性备份；要回到创建快照功能之前的旧程序，必须使用相应的旧版本升级前备份。旧程序不能安全读取并执行新快照批次。
- 回退界面或其他模块时，保留新版数据库协议和快照读取能力。不得直接让旧版执行器访问已升级的业务库。
- 不要混用备份与不同时间的 WAL、SHM 或 journal 文件。不要使用未完成的 .partial 备份恢复。

## 验证范围

自动化回归覆盖配置服务、模板管理、数据库迁移、旧批次兼容、快照同步、任务启动与释放、流程画布、课程重登、插件热加载和发布保护。热加载回归验证多线程批次订阅、原子文件替换、失败后的旧版本保留、无重复执行以及暂停和停止。浏览器自检使用本地页面和合成用户，调用实际 Task、TaskBatchExecutor 和 Playwright 浏览器管理器。在监控节点运行中替换插件文件，验证新版成功执行，并校验成功数、失败数及资源释放。既有业务组件执行会访问外部学习或其他业务平台，现阶段使用语法检查、代表性实际组件加载以及本地执行替代，真实平台验收需要对应测试环境与账号。
