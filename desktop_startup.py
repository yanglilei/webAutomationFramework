"""源码部署的 Windows 登录入口。启动目录由系统决定，先定位工程。"""
import os
from pathlib import Path
import runpy


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    runpy.run_module("src.ui.ui_main_window", run_name="__main__")
