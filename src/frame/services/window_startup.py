"""按当前 Windows 用户设置登录启动。"""
import sys
from pathlib import Path


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "MonsterAutomation"


def startup_command():
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable)}" --startup'
    launcher = Path(__file__).resolve().parents[3] / "desktop_startup.py"
    executable = Path(sys.executable).with_name("pythonw.exe")
    return f'"{executable if executable.is_file() else sys.executable}" "{launcher}" --startup'


def set_startup_enabled(enabled):
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(key, VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
