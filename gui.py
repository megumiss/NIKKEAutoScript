import sys
import threading
from multiprocessing import Event, Process

# import pyuac
from module.logger import logger
from module.webui.setting import State

# if not pyuac.isUserAdmin():
#     try:
#         pyuac.runAsAdmin(False)
#         sys.exit(0)
#     except Exception:
#         sys.exit(1)

def cleanup_desktop_launcher() -> bool:
    """清理项目根目录的桌面启动器，并返回是否继续启动后端。

    BAT 等外部启动方式会直接删除未被占用的 nkas.exe。当前进程由该 exe
    启动时，先创建脱离桌面壳 Job Object 的 PowerShell 清理进程，再弹窗并
    终止启动器；清理进程等待启动器退出后删除文件，避免 Windows 文件占用。
    """
    import ctypes
    import os
    import subprocess
    from pathlib import Path

    import psutil

    launcher = Path(__file__).resolve().with_name('nkas.exe')
    if not launcher.is_file():
        return True

    launcher_process = None
    process = psutil.Process()
    while True:
        try:
            process = process.parent()
            if process is None:
                break
            name = process.name()
            executable = process.exe()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            break
        if name.lower() == 'nkas.exe' and Path(executable).resolve() == launcher:
            launcher_process = process
            break

    if launcher_process is None:
        try:
            launcher.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f'桌面启动器删除失败：{launcher}，{e}')
        else:
            logger.info(f'已删除桌面启动器：{launcher}')
        return True

    env = os.environ.copy()
    env['NKAS_DESKTOP_LAUNCHER_PID'] = str(launcher_process.pid)
    env['NKAS_DESKTOP_LAUNCHER_PATH'] = str(launcher)
    command = (
        'Wait-Process -Id ([int]$env:NKAS_DESKTOP_LAUNCHER_PID) -ErrorAction SilentlyContinue; '
        'Remove-Item -LiteralPath $env:NKAS_DESKTOP_LAUNCHER_PATH -Force -ErrorAction Stop'
    )
    message = 'exe 启动方式已停用，请改用项目目录下的 start_nkas.bat。\n关闭此提示后将退出并删除 nkas.exe。'
    try:
        subprocess.Popen(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB | subprocess.CREATE_NO_WINDOW,
            env=env,
        )
    except OSError as e:
        logger.error(f'桌面启动器清理进程创建失败：{e}')
        message = 'exe 启动方式已停用，请改用项目目录下的 start_nkas.bat。\n自动删除失败，请退出后手动删除 nkas.exe。'

    ctypes.windll.user32.MessageBoxW(0, message, '请改用 start_nkas.bat', 0x00010030)
    try:
        launcher_process.terminate()
    except psutil.NoSuchProcess:
        pass
    except psutil.AccessDenied as e:
        logger.error(f'桌面启动器退出失败：{e}')
    return False


def func(ev: threading.Event):
    import argparse
    import asyncio
    import sys

    import uvicorn

    if sys.platform.startswith("win"):
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    State.restart_event = ev

    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--host',
        type=str,
        help='Host to listen. Default to WebuiHost in deploy setting',
    )
    parser.add_argument(
        '-p',
        '--port',
        type=int,
        help='Port to listen. Default to WebuiPort in deploy setting',
    )
    # parser.add_argument(
    #     "-k", "--key", type=str, help="Password of nkas. No password by default"
    # )
    parser.add_argument(
        "--electron", action="store_true", help="Runs by electron client."
    )
    # parser.add_argument(
    #     "--ssl-key", dest="ssl_key", type=str, help="SSL key file path for HTTPS support"
    # )
    # parser.add_argument(
    #     "--ssl-cert", type=str, help="SSL certificate file path for HTTPS support"
    # )
    parser.add_argument(
        "--run",
        nargs="+",
        type=str,
        help="Run nkas by config names on startup",
    )
    args, _ = parser.parse_known_args()

    host = args.host or State.deploy_config.WebuiHost or "0.0.0.0"
    port = args.port or int(State.deploy_config.WebuiPort) or 12271
    # ssl_key = args.ssl_key or State.deploy_config.WebuiSSLKey
    # ssl_cert = args.ssl_cert or State.deploy_config.WebuiSSLCert
    # ssl = ssl_key is not None and ssl_cert is not None
    State.electron = args.electron

    logger.hr("Launcher config")
    logger.attr("Host", host)
    logger.attr("Port", port)
    # logger.attr("SSL", ssl)
    logger.attr("Electron", args.electron)
    logger.attr("Reload", ev is not None)

    if State.electron:
        # https://github.com/LmeSzinc/AzurLaneAutoScript/issues/2051
        logger.info("Electron detected, remove log output to stdout")
        from module.logger import console_hdlr
        logger.removeHandler(console_hdlr)

    if not cleanup_desktop_launcher():
        return

    # if ssl_cert is None and ssl_key is not None:
    #     logger.error("SSL key provided without certificate. Please provide both SSL key and certificate.")
    # elif ssl_key is None and ssl_cert is not None:
    #     logger.error("SSL certificate provided without key. Please provide both SSL key and certificate.")

    # if ssl:
    #     uvicorn.run("module.webui.app:app", host=host, port=port, factory=True, ssl_keyfile=ssl_key, ssl_certfile=ssl_cert)
    # else:
    uvicorn.run("module.webui.app:app", host=host, port=port, factory=True)


if __name__ == "__main__":
    # Linux 下 multiprocessing 默认 fork，worker 继承主进程内存，代码更新后
    # 重启的 worker 仍加载旧模块；改用 spawn 让子进程重新 import 磁盘代码。
    # Windows 默认即为 spawn，无需设置。
    if sys.platform != "win32":
        import multiprocessing as mp
        mp.set_start_method("spawn", force=True)
    if State.deploy_config.EnableReload:
        should_exit = False
        while not should_exit:
            event = Event()
            process = Process(target=func, args=(event,))
            process.start()
            while not should_exit:
                try:
                    b = event.wait(1)
                except KeyboardInterrupt:
                    should_exit = True
                    break
                if b:
                    process.kill()
                    break
                elif process.is_alive():
                    continue
                else:
                    should_exit = True
    else:
        func(None)
