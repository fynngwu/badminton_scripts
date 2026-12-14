"""Windows 单机托盘。使用 uv 的基础 pythonw，依赖同步结束后才加载 pywin32。"""
import argparse
import ctypes
import logging
import os
import re
import site
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SESSION = ROOT / ".setup-state" / "tray"
LOGS = ROOT / "logs"
TITLE = "场馆预约助手"
parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, default=8000)
PORT = parser.parse_args().port
HIDDEN = subprocess.CREATE_NO_WINDOW


def take_over(lock):
    import msvcrt

    deadline = time.monotonic() + 90
    while True:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            (SESSION / "replace").touch()
            if time.monotonic() >= deadline:
                raise RuntimeError("等待本项目旧托盘退出超时")
            time.sleep(.2)
    for name in ("collector.ready", "server.ready", "stop", "update", "replace"):
        (SESSION / name).unlink(missing_ok=True)


def prepare():
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", "start-collector.ps1", "-PrepareOnly", "-Port", str(PORT)],
                            creationflags=HIDDEN, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    output = result.stdout.decode("utf-8", "replace").strip()
    logging.info("%s", output)
    if result.returncode:
        raise RuntimeError(f"启动准备失败 ({result.returncode})\n{output[-700:]}")
    site.addsitedir(str(ROOT / "apps/collector/.venv/Lib/site-packages"))


def start_service(name, job, args):
    import msvcrt
    import win32con as con
    import win32job
    import win32process as proc

    exe = ROOT / "apps" / name / ".venv/Scripts/python.exe"
    cmd = subprocess.list2cmdline([str(exe), "-u", "-m", name + ".app", *args])
    info = proc.STARTUPINFO()
    info.dwFlags = con.STARTF_USESTDHANDLES
    output = logging.getLogger().handlers[0].stream
    with open(os.devnull, "rb") as null:
        for file in (null, output):
            os.set_inheritable(file.fileno(), True)
        info.hStdInput = msvcrt.get_osfhandle(null.fileno())
        info.hStdOutput = info.hStdError = msvcrt.get_osfhandle(output.fileno())
        process, thread, pid, _ = proc.CreateProcess(str(exe), cmd, None, None, True,
            HIDDEN | con.CREATE_SUSPENDED, None, str(ROOT), info)
    try:
        os.set_inheritable(output.fileno(), False)
        win32job.AssignProcessToJobObject(job, process)
        proc.ResumeThread(thread)
    except Exception:
        proc.TerminateProcess(process, 1)
        raise
    logging.info("启动 %s PID %s", name, pid)
    return process


def services():
    import win32con as con
    import win32api
    import win32event
    import win32gui as gui
    import win32job
    import win32process

    job = win32job.CreateJobObject(None, None)
    kind = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, kind)
    limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, kind, limits)
    url = f"http://127.0.0.1:{PORT}/"
    stop = SESSION / "stop"
    update = SESSION / "update"
    children = {}

    def click(hwnd, msg, wp, event):
        if event == con.WM_LBUTTONDBLCLK:
            os.startfile(url)
        elif event == con.WM_RBUTTONUP:
            gui.SetForegroundWindow(hwnd)
            choice = gui.TrackPopupMenu(menu, con.TPM_RETURNCMD | con.TPM_RIGHTBUTTON,
                                       *gui.GetCursorPos(), 0, hwnd, None)
            if choice == 1:
                os.startfile(url)
            elif choice == 2:
                os.startfile(LOGS)
            elif choice == 3:
                stop.touch()
        return 0

    menu = gui.CreatePopupMenu()
    for i, label in enumerate(("打开网页", "查看日志", "退出程序"), 1):
        gui.AppendMenu(menu, con.MF_STRING, i, label)
    wc = gui.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName = "CourtTray"
    wc.lpfnWndProc = {con.WM_USER: click}
    hwnd = gui.CreateWindow(gui.RegisterClass(wc), TITLE, 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    icon = gui.LoadIcon(0, con.IDI_APPLICATION)
    gui.Shell_NotifyIcon(gui.NIM_ADD, (hwnd, 1, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP,
                                      con.WM_USER, icon, TITLE))
    try:
        os.environ.update(COURT_SESSION=str(SESSION), PYTHONIOENCODING="utf-8")
        for name, args in (("collector", []), ("server", ["--host", "0.0.0.0", "--port", str(PORT),
                           "--data-dir", ".", "--config-template", "apps/server/config.example.toml"])):
            children[name] = start_service(name, job, args)
            deadline = time.monotonic() + 60
            opened = False
            while True:
                gui.PumpWaitingMessages()
                if stop.exists() or (SESSION / "replace").exists():
                    return False
                if update.exists():
                    return True
                for service, handle in children.items():
                    if win32event.WaitForSingleObject(handle, 0) == 0:
                        raise RuntimeError(f"{service} 提前退出，退出码 {win32process.GetExitCodeProcess(handle)}")
                if not opened and (SESSION / f"{name}.ready").exists():
                    if name == "collector":
                        break
                    os.startfile(url)
                    opened = True
                if not opened and time.monotonic() >= deadline:
                    raise TimeoutError(f"{name} 进程仍在运行，等待就绪超时")
                time.sleep(.15)
    finally:
        stop.touch()
        if children and win32event.WaitForMultipleObjects(list(children.values()), True, 30000):
            logging.warning("服务退出超时，回收本实例的进程树")
            win32job.TerminateJobObject(job, 1)
            if win32event.WaitForMultipleObjects(list(children.values()), True, 5000):
                raise TimeoutError("服务尚未退出，取消更新")
        job.Close()
        gui.Shell_NotifyIcon(gui.NIM_DELETE, (hwnd, 1))
        gui.DestroyWindow(hwnd)


def pull():
    os.environ.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", COURT_UPDATE_ERROR="")

    def git(*args):
        result = subprocess.run(["git", *args], stdin=subprocess.DEVNULL, capture_output=True,
                                creationflags=HIDDEN, timeout=60, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"Git 退出码 {result.returncode}")
        return result.stdout.strip()

    try:
        if git("branch", "--show-current") != "main" or git("status", "--porcelain", "-uno"):
            raise RuntimeError("请确认分支为 main 且没有未提交的修改")
        logging.info("%s", git("pull", "--ff-only", "origin", "main"))
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        reason = re.sub(r"://[^/\s]+@", "://***@", str(exc))
        reason = re.sub(r"([?&][^=\s&]+)=[^&\s]+", r"\1=***", reason)
        reason = re.sub(r"(?i)(authorization:\s*).+", r"\1***", reason)
        logging.error("更新失败：%s", reason)
        os.environ["COURT_UPDATE_ERROR"] = "上次更新失败：" + reason[:400]


def main():
    os.chdir(ROOT)
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        os.environ.pop(key, None)
    LOGS.mkdir(exist_ok=True)
    SESSION.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOGS / "launcher.log", encoding="utf-8", level=logging.INFO,
                        format="[%(asctime)s] %(message)s")
    with (SESSION / "owner.lock").open("a+b") as lock:
        take_over(lock)
        prepare()
        if (SESSION / "replace").exists() or not services():
            return
        pull()
        if (SESSION / "replace").exists():
            return
    subprocess.Popen([sys.executable, "-I", str(ROOT / "tray.pyw"), *sys.argv[1:]], creationflags=HIDDEN)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        logging.exception("启动器异常")
        ctypes.windll.user32.MessageBoxW(None, f"{error}\n详见 {LOGS / 'launcher.log'}", TITLE, 16)
