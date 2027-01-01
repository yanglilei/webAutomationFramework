"""在独立目录构建小怪兽发布候选版，源码和既有发布包保持原样。"""
import argparse
import ast
import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys

from src.license_endpoint import license_endpoint

ROOT=Path(__file__).resolve().parent
MODULES=("src.frame.task","src.utils.jwt_utils","src.utils.hardware_finger_utils",
         "src.utils.rsa_key_utils","src.frame.common.license_client")
TESTS=("test_config_service.py","test_workflow_editor.py","test_template_settings.py",
       "test_batch_snapshot.py","test_batch_config_edit.py","test_config_safety.py","test_batch_release.py","test_release_compatibility.py",
       "test_course_relogin.py","test_hot_reload.py","test_license_dispatch.py","test_license_lifecycle.py")
RELOGIN_FIXTURE = Path("components/monitor_course/study_enaea_monitor_course.py")
RESOURCE_FILES=("public_key.pem","common.onnx","common_det.onnx","common_old.onnx")
HIDDEN=("comtypes.stream","dateutil","faker","greenlet","jinja2","jwt","markupsafe","openpyxl","pandas",
        "playwright","pyautogui","psutil","PIL","pydantic_core","PyQt5","pyperclip",
        "pywin32_system32","win32crypt","pytz","sqlite3","tenacity","dataclass_wizard")
CONDA_DLLS=("libexpat.dll","ffi.dll","sqlite3.dll","libjpeg.dll","libwebpmux.dll",
            "libwebp.dll","libwebpdemux.dll","avif.dll","tk86t.dll","tcl86t.dll")


def build_environment(python,stage,work):
    prefix=Path(python).parent
    folders=[prefix,prefix/"Library/bin",prefix/"Library/mingw-w64/bin",
             prefix/"Library/usr/bin",prefix/"Scripts",prefix/"DLLs"]
    env=dict(os.environ)
    env.pop('MONSTER_SMOKE_INSTALLED_LAYOUT', None)
    env.update(PYTHONPATH=str(stage),QT_QPA_PLATFORM="offscreen",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PYTHONIOENCODING="utf-8",PYINSTALLER_CONFIG_DIR=str(work/"pyinstaller-cache"),
               MONSTER_SMOKE_BROWSER=str(ROOT/"Chrome/Application/chrome.exe"))
    env["PATH"]=os.pathsep.join([str(p) for p in folders if p.is_dir()]+[env.get("PATH","")])
    return env


def module_path(root,module,suffix=".py"):
    return root.joinpath(*module.split(".")).with_suffix(suffix)


def imports_in(path):
    modules=set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"),filename=str(path))):
        if isinstance(node,ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node,ast.ImportFrom) and not node.level and node.module:
            modules.add(node.module)
    return modules


def copy_tree(src,dst):
    shutil.copytree(src,dst,ignore=shutil.ignore_patterns("__pycache__","*.pyc","*.pyo"))


def run(command,cwd,log,env,timeout=1200):
    print("运行",log.name,flush=True)
    with log.open("w",encoding="utf8") as output:
        proc=subprocess.Popen([str(i) for i in command],cwd=cwd,env=env,stdout=output,stderr=subprocess.STDOUT)
        try:
            code=proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            import psutil
            try:
                parent=psutil.Process(proc.pid)
                for child in parent.children(recursive=True):
                    try:child.kill()
                    except psutil.NoSuchProcess:pass
                parent.kill()
            except psutil.NoSuchProcess:pass
            proc.wait()
            raise RuntimeError(f"{log.name} 超时")
    if code:
        tail=log.read_text(encoding="utf8",errors="replace").splitlines()[-25:]
        raise RuntimeError(f"{log.name} 退出码 {code}\n"+"\n".join(tail))
    print("通过",log.name,flush=True)


def verify_archive(exe, bundle):
    from PyInstaller.archive.readers import CArchiveReader

    exe = Path(exe)
    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive(next(name for name in archive.toc if name.endswith('.pyz')))
    entries = {name.replace('\\', '/').casefold() for name in archive.toc}
    python_modules = {name.casefold() for name in pyz.toc}
    if "release_build" in python_modules:
        raise RuntimeError("客户程序不得包含打包脚本")
    required = {'src.ui.ui_crm_connection'} | {
        'src.frame.services.' + name for name in
        ('crm_agent', 'crm_delivery', 'crm_review', 'crm_inventory', 'template_transfer', 'crm_components', 'resource_pool')}
    if any(name.startswith("src.frame.common.key_client") for name in python_modules | {x.replace("/", ".") for x in entries}):
        raise RuntimeError("归档不得包含旧授权管理模块")
    missing = required - python_modules
    if missing:
        raise RuntimeError(f'归档缺少 CRM 模块 {sorted(missing)}')
    if bundle == 'onedir':
        entries.update(path.relative_to(exe.parent / '_internal').as_posix().casefold()
                       for path in (exe.parent / '_internal').rglob('*') if path.is_file())
    for prefix in ('components', 'components_deps'):
        if any(name == prefix or name.startswith(prefix + '/') for name in entries) or any(
                name == prefix or name.startswith(prefix + '.') for name in python_modules):
            raise RuntimeError(f'主程序归档不允许携带 {prefix}')
    for module in MODULES:
        resource = module.replace('.', '/')
        if resource + '.pyd' not in entries:
            raise RuntimeError(f'归档缺少扩展模块 {module}.pyd')
        if module in python_modules or any(resource + suffix in entries for suffix in ('.py', '.pyc', '.pyo')):
            raise RuntimeError(f'归档包含受保护模块的 Python 产物 {module}')


def publish_update(exe, out):
    out.mkdir(parents=True)
    temporary = out / f'{exe.name}.partial'
    try:
        shutil.copy2(exe, temporary)
        temporary.replace(out / exe.name)
    finally:
        temporary.unlink(missing_ok=True)


def package_stage(stage,work,out,python,exe_name,env,hidden,run_browser,result,*,bundle,update_only):
    name = Path(exe_name).stem
    distpath = work / "pyinstaller-dist"
    command=[python,"-m","PyInstaller",f"--{bundle}","--noconfirm","--windowed","--name",name,
              "--icon",stage/"xgs.ico","--add-data",f"{stage / 'xgs.ico'}{os.pathsep}.",
              "--paths",stage,"--distpath",distpath,"--workpath",work/"pyinstaller-work",
              "--specpath",work/"spec","--noupx","--exclude-module","components","--exclude-module","components_deps",
              "--exclude-module","src.frame.common.key_client","--exclude-module","src.frame.common.key_client_worker"]
    for module in sorted(hidden):command.extend(["--hidden-import",module])
    # Conda Python 的核心 DLL 及 Pillow 编解码器通常位于 Library/bin。
    libdir=Path(python).parent/"Library/bin"
    for filename in CONDA_DLLS:
        dll=libdir/filename
        if dll.is_file():command.extend(["--add-binary",f"{dll}{os.pathsep}."])
    command.append(stage/"src/ui/ui_main_window.py")
    run(command,stage,work/"05-pyinstaller.log",env,1800)
    verification_dir = distpath / name if bundle == 'onedir' else distpath
    exe = verification_dir / exe_name
    if not exe.is_file():raise RuntimeError("打包未生成 exe")
    result["steps"].append(bundle)
    run([python, '-c', 'import sys; from release_build import verify_archive; verify_archive(*sys.argv[1:])',
         exe, bundle], ROOT, work / '05-archive-check.log', env, 60)
    result['steps'].append('archive_check')
    result['exe'] = str(exe)
    if not run_browser:
        result['note'] = '未运行浏览器自检，产物仅保留在内部构建目录'
        return

    shutil.copy2(ROOT/"xgs.ico",verification_dir/"xgs.ico")
    copy_tree(stage/"conf",verification_dir/"conf")
    copy_tree(ROOT/"Chrome",verification_dir/"Chrome")
    (verification_dir/"data").mkdir()
    result["steps"].append("resources")
    smoke=work/"frozen-smoke.json"
    # 运行阶段使用原始系统 PATH，验证 exe 不依赖开发环境 DLL。
    frozen_env={**os.environ,"QT_QPA_PLATFORM":"offscreen","MONSTER_SMOKE_BROWSER":"","PYTHONPATH":""}
    frozen_env.pop('MONSTER_SMOKE_INSTALLED_LAYOUT', None)
    if os.name=="nt":
        windows=Path(os.environ.get("SystemRoot",r"C:\Windows"))
        frozen_env["PATH"]=os.pathsep.join(str(p) for p in (windows/"System32",windows,windows/"System32/Wbem"))
    run([exe,"--release-smoke",smoke],work,work/"06-frozen-smoke.log",frozen_env,500 if frozen_env.get("XGS_SMOKE_CUTOFF") == "1" else 180)
    check=json.loads(smoke.read_text(encoding="utf8"))
    if (not check["ok"] or not check["frozen"] or not check["task_module"].endswith(".pyd")
            or check["license_environment"] != result["license_environment"]
            or check["activation"] != result["activation"] or check["app_title"] != result["app_title"]):
        raise RuntimeError("EXE 自检未通过")
    result["steps"].append("frozen_smoke")

    if update_only:
        publish_update(exe, out)
    else:
        shutil.copytree(verification_dir, out)
    exe = out / exe_name
    result["exe"]=str(exe)
    with exe.open("rb") as fh:result["sha256"]=hashlib.file_digest(fh,"sha256").hexdigest()
    result['candidate'] = str(out)
    result["ok"]=True
    print("交付目录",out,flush=True)


def license_settings(environment: str) -> tuple[str, str]:
    config = LICENSE_CONFIG.get(environment)
    if config is None:
        raise ValueError(f"未知打包环境：{environment}")
    url = config.get("url", "").strip()
    if not url:
        raise ValueError(f"请在 LICENSE_CONFIG 中填写 {environment} 的授权服务根地址")
    url = license_endpoint(url, environment)
    key = config.get("public_key", "").strip()
    try:
        valid_key = len(base64.b64decode(key, validate=True)) == 32
    except ValueError:
        valid_key = False
    if not valid_key:
        raise ValueError(f"请从 {environment} 对应的 CRM 后台复制打包公钥")
    return url, key


class SingleChoiceAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        flag = f"_{self.dest}_supplied"
        if getattr(namespace, flag, False):
            parser.error(f"仅允许指定一次 {option_string}")
        setattr(namespace, flag, True)
        setattr(namespace, self.dest, values)


def build(version="2.1.0", python=None, app_name="小怪兽", run_browser=True, *, edition, environment,
          bundle="onefile", exe_name=None, update_only=False):
    if edition not in ("customer", "internal"):
        raise ValueError("必须指定客户版或内部版")
    activate = edition == "customer"
    if activate:
        url, public_key = license_settings(environment)
    else:
        environment = url = public_key = ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*",version):
        raise ValueError("版本号只能使用字母、数字、点和连字符")
    if bundle not in {"onefile", "onedir"}:
        raise ValueError("发布包格式必须为 onefile 或 onedir")
    if update_only and bundle != "onefile":
        raise ValueError("仅 EXE 更新包需要使用 onefile 格式")
    if exe_name is None:
        exe_name = f'{app_name}.exe' if bundle == 'onefile' else f'{app_name}V{version}.exe'
    if (not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+\.exe', exe_name, re.IGNORECASE)
            or PureWindowsPath(exe_name).is_reserved()):
        raise ValueError("EXE 名须为有效的 Windows 文件名，以 .exe 结尾")
    python=Path(python or sys.executable).resolve()
    stamp=datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    work=ROOT/"tmp"/"release-builds"/stamp
    stage=work/"webAutomationFramework"
    label = f"{edition}-{environment}" if activate else edition
    out=ROOT/"dist"/f"{app_name}V{version}-{label}-candidate-{stamp}"
    work.mkdir(parents=True)
    stage.mkdir()
    app_title = f"{app_name}Test" if environment == "local" else f"{app_name}V{version}"
    result={"version":version,"app_title":app_title,"activation":activate,"edition":edition,"bundle":bundle,"update_only":update_only,
            "license_environment":environment, "work":str(work),"candidate":None,
            "steps":[],"ok":False}
    result_file=work/"build-result.json"
    env=build_environment(python,stage,work)
    try:
        shutil.copytree(ROOT/"src",stage/"src",ignore=shutil.ignore_patterns("__pycache__","*.pyc","*.pyd","*.so","*.c"))
        copy_tree(ROOT/"cython_script",stage/"cython_script")
        fixture = work / 'test-fixtures' / RELOGIN_FIXTURE
        fixture.parent.mkdir(parents=True)
        shutil.copy2(ROOT / RELOGIN_FIXTURE, fixture)
        test_env = {**env, 'PYTHONPATH': os.pathsep.join((str(stage), str(work / 'test-fixtures')))}
        (stage/"test").mkdir()
        for name in TESTS:
            shutil.copy2(ROOT/"test"/name,stage/"test"/name)
        shutil.copy2(ROOT/"xgs.ico",stage/"xgs.ico")
        (stage/"conf").mkdir()
        for name in RESOURCE_FILES:
            shutil.copy2(ROOT/"conf"/name,stage/"conf"/name)
        copy_tree(ROOT/"conf"/"playwright_stealth_js",stage/"conf"/"playwright_stealth_js")
        constants=stage/"src/frame/common/constants.py"
        raw=constants.read_text(encoding="utf8")
        title = app_name + {"local": "（本地测试）", "production": "", "": "（内部版）"}[environment]
        for key,value in (("APP_NAME",title),("APP_TITLE",app_title),("VERSION",version),
                          ("IS_NEED_ACTIVATION",activate),("LICENSE_ENV",environment),
                          ("LICENSE_URL",url),("LICENSE_PUBLIC_KEY",public_key)):
            raw,count=re.subn(r"(?m)^"+key+r"\s*=.*$",lambda _:key+" = "+repr(value),raw,count=1)
            if count!=1:raise ValueError(f"常量 {key} 未找到")
        # 通用业务回归使用源码的本地设置，随后用实际版本开关执行授权及浏览器自检。
        test_cmd=[python,"-m","pytest","-q","-s","--tb=short"]+[f"test/{n}" for n in TESTS]
        run(test_cmd,stage,work/"01-source-tests.log",test_env)
        result["steps"].append("source_tests")
        hidden=set(HIDDEN)|set(MODULES)
        for module in MODULES:
            hidden.update(imports_in(module_path(stage,module)))
        run([python,"-m","cython_script.frame","build_ext","--inplace"],stage,work/"02-cython.log",env)
        for module in MODULES:
            if not module_path(stage,module,".pyd").is_file():
                raise RuntimeError(f"缺少新编译模块 {module}")
        result["steps"].append("fresh_cython")
        archived=work/"compiled-source"
        archived.mkdir()
        for module in MODULES:
            module_path(stage,module).rename(archived/(module+".py"))
        run(test_cmd,stage,work/"03-compiled-tests.log",test_env)
        result["steps"].append("compiled_tests")
        constants.write_text(raw,encoding="utf8")
        if run_browser:
            smoke=work/"compiled-smoke.json"
            run([python,"-m","src.ui.ui_main_window","--release-smoke",smoke],stage,work/"04-compiled-smoke.log",env,150)
            check=json.loads(smoke.read_text(encoding="utf8"))
            if (not check["ok"] or not check["task_module"].endswith(".pyd")
                    or check["license_environment"] != environment or check["activation"] != activate
                    or check["app_title"] != app_title):
                raise RuntimeError("编译后自检未通过")
            result["steps"].append("compiled_smoke")
        package_stage(stage,work,out,python,exe_name,env,hidden,run_browser,result,
                      bundle=bundle,update_only=update_only)
    except Exception as exc:
        result["error"]=str(exc)
        raise
    finally:
        result_file.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
        print("构建报告",result_file,flush=True)
    return result


# 地址和公钥必须来自同一套 CRM。公钥从“软件服务 → 软件授权管理 → 打包公钥”复制。
# 只填写打包公钥，不要填写私钥、字段密钥或激活码。
LICENSE_CONFIG = {
    "local": {  # 本机测试，仅允许回环地址。
        "url": "http://127.0.0.1:5080",
        "public_key": "hls8zTI9WLQqG8Ks+THWD2Tjr9UYDidvY6HHNPtBpXY=",
    },
    "production": {  # 正式发包前填写 HTTPS 根地址（不含 /api/v1）及对应公钥。
        "url": "",
        "public_key": "",
    },
}


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    # 软件版本号。省略时使用下方默认值，也可用 --version 2.1.8 临时指定。
    parser.add_argument("--version", default="4.0.0")

    # customer 客户版需要激活，internal 内部版免激活并忽略授权配置。
    parser.add_argument("--edition", default="customer", choices=("customer", "internal"), action=SingleChoiceAction)

    # local 连接本机 CRM，production 用于正式发包。切换环境只需改这里的 default。
    parser.add_argument("--environment", default="local", choices=LICENSE_CONFIG.keys(), action=SingleChoiceAction)

    # 默认使用当前 Python 解释器。指定其他环境时传入完整路径，例如 --python "D:\envs\xgs\python.exe"。
    parser.add_argument("--python", default=sys.executable)

    # --bundle onefile 将程序依赖打入 EXE（默认），--bundle onedir 将依赖放在 EXE 旁的 _internal 目录。
    parser.add_argument("--bundle", choices=("onefile", "onedir"), default="onefile")

    # 自定义主程序文件名，须带 .exe 后缀。例如 --exe-name "小怪兽.exe" 可沿用原快捷方式。
    parser.add_argument("--exe-name", default=None)

    # 默认生成完整安装目录。加上 --update-only 仅交付 EXE，限 onefile 模式，适合更新已有安装。
    parser.add_argument("--update-only", action="store_true")

    # 默认执行浏览器自检。加上 --skip-browser 跳过自检，产物仅保留在内部构建目录。
    parser.add_argument("--skip-browser", action="store_true")

    args = parser.parse_args(argv)
    return build(
        version=args.version,
        edition=args.edition,
        environment=args.environment,
        python=args.python,
        bundle=args.bundle,
        exe_name=args.exe_name or f"小怪兽V{args.version}.exe",
        update_only=args.update_only,
        run_browser=not args.skip_browser,
    )


if __name__ == "__main__":
    main()
