"""Opt-in Windows desktop activation task for the portable executable."""
import ctypes
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET

from tray_native import APP_ID

NAME = "Codex Compactions Tray"
SOURCE = "codex-compactions/tray-v1"
SCHEMA = "http://schemas.microsoft.com/windows/2004/02/mit/task"
CHANNEL = "Microsoft-Windows-AppModel-Runtime/Admin"
SUBSCRIPTION = (
    f'<QueryList><Query Id="0" Path="{CHANNEL}"><Select Path="{CHANNEL}">'
    f"*[System[EventID=201] and EventData[Data[@Name='ApplicationName']='{APP_ID}']]"
    "</Select></Query></QueryList>"
)
EXE = Path(sys.executable).resolve()
RUNTIME = EXE.parent / "runtime"
MANUAL = RUNTIME / "manual-only"
NOT_FOUND = 0x80070002


class FollowError(Exception):
    pass


def system_command(program, *args):
    path = Path(os.environ["SystemRoot"]) / "System32" / program
    return subprocess.run([str(path), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                          timeout=12, check=False)


def current_sid():
    result = system_command("whoami.exe", "/user", "/fo", "csv", "/nh")
    found = re.search(rb'"(S-1-\d+(?:-\d+)+)"\s*$', result.stdout)
    if result.returncode or not found:
        raise FollowError("无法确认当前 Windows 用户，未更改计划任务。")
    return found[1].decode("ascii")


def definition(sid):
    """Use the same task identity and arguments as tray-task.ps1."""
    task = ET.Element("Task", version="1.2", xmlns=SCHEMA)
    ET.SubElement(ET.SubElement(task, "RegistrationInfo"), "Source").text = SOURCE
    event = ET.SubElement(ET.SubElement(task, "Triggers"), "EventTrigger")
    ET.SubElement(event, "Subscription").text = SUBSCRIPTION
    ET.SubElement(event, "Delay").text = "PT2S"
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="Owner")
    ET.SubElement(principal, "UserId").text = sid
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, "Settings")
    ET.SubElement(settings, "MultipleInstancesPolicy").text = "IgnoreNew"
    ET.SubElement(settings, "DisallowStartIfOnBatteries").text = "false"
    ET.SubElement(settings, "StopIfGoingOnBatteries").text = "false"
    ET.SubElement(settings, "ExecutionTimeLimit").text = "PT0S"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="Owner"), "Exec")
    ET.SubElement(action, "Command").text = str(EXE)
    ET.SubElement(action, "Arguments").text = "--background"
    ET.SubElement(action, "WorkingDirectory").text = str(EXE.parent)
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def status():
    result = system_command("schtasks.exe", "/Query", "/TN", NAME, "/XML", "/HRESULT")
    if result.returncode == NOT_FOUND:
        return "missing"
    if result.returncode:
        raise FollowError("无法读取 Windows 计划任务。请检查任务计划程序和当前用户的权限。")
    # schtasks can emit an OEM-encoded stream with a UTF-16 XML declaration.
    raw = result.stdout
    encoding = "utf-16" if raw.startswith(b"\xff\xfe") else "oem"
    task = ET.fromstring(raw.decode(encoding))
    ns = {"": SCHEMA}
    actions = task.find("Actions", ns)
    command = task.findtext("Actions/Exec/Command", "", ns)
    principal = task.find("Principals/Principal", ns)
    if (task.findtext("RegistrationInfo/Source", "", ns) != SOURCE
            or actions is None or len(actions) != 1
            or not command or Path(command) != EXE
            or task.findtext("Actions/Exec/Arguments", "", ns) != "--background"
            or principal is None or principal.findtext("UserId", "", ns) != current_sid()
            or principal.findtext("LogonType", "", ns) != "InteractiveToken"
            or principal.findtext("RunLevel", "LeastPrivilege", ns) != "LeastPrivilege"):
        raise FollowError("检测到其他安装或用户的同名计划任务，已保留原设置。"
                          "如需迁移，请先从原目录取消联动。")
    return "disabled" if task.findtext("Settings/Enabled", "true", ns) == "false" else "enabled"


def install():
    if status() != "missing":
        raise FollowError("计划任务已存在，未覆盖原设置。")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=RUNTIME, suffix=".xml", delete_on_close=False) as xml:
        xml.write(definition(current_sid()))
        xml.close()
        # Do not force replacement, even if another task appeared after the check.
        result = system_command("schtasks.exe", "/Create", "/TN", NAME, "/XML", xml.name, "/HRESULT")
    if result.returncode or status() != "enabled":
        raise FollowError("未能确认联动已启用。请检查 Windows 任务计划程序和当前用户的权限。")
    MANUAL.unlink(missing_ok=True)


def remove():
    # Re-check ownership after the user has confirmed the dialog.
    if status() != "missing":
        result = system_command("schtasks.exe", "/Delete", "/TN", NAME, "/F", "/HRESULT")
        if result.returncode or status() != "missing":
            raise FollowError("未能确认联动已取消，请检查 Windows 任务计划程序。")
    remember_manual()


def remember_manual():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    MANUAL.touch(exist_ok=True)


def configure(*, initial=False):
    """Ask on the first interactive launch. Never prompt in a scheduled process."""
    title = "Codex 会话统计"
    message = ctypes.windll.user32.MessageBoxW
    try:
        if initial and MANUAL.is_file():
            return False
        state = status()
        if initial and state == "enabled":
            return True
        if state == "missing":
            answer = message(None, "要随 Codex 桌面应用自动启动和退出吗？\n\n"
                             "选择“是”会为当前用户创建计划任务，程序将从此目录启动。\n"
                             "选择“否”可手动启动。以后可右键托盘图标更改。", title, 0x24)
            if answer == 6:  # IDYES
                install()
                if not initial:
                    message(None, "已启用联动。下次启动 Codex 时，托盘会自动出现。", title, 0x40)
                return True
            remember_manual()
            return False
        prompt = ("联动任务已被禁用。要移除它以便重新设置吗？" if state == "disabled"
                  else "要取消随 Codex 启动吗？\n\n将移除当前用户的联动任务，本次托盘会继续运行。")
        if message(None, prompt, title, 0x124) == 6:
            remove()
            message(None, "已移除联动任务。以后可以手动启动。", title, 0x40)
            return False
        return state == "enabled"
    except FollowError as error:
        message(None, str(error), title, 0x30)
    except (OSError, subprocess.SubprocessError, ET.ParseError, UnicodeError):
        message(None, "无法完成联动设置。请确认已完整解压到可写目录，并检查任务计划程序。", title, 0x30)
    return False
