import argparse
import json
import logging
import os
import queue
import subprocess
import threading
import time
from multiprocessing import Event, Pipe, Process
from typing import Dict, List, Tuple, Union

import inflection
import psutil
from rich.console import Console, ConsoleRenderable

from module.base.utils import set_preview_queue
from module.config.utils import filepath_config
from module.submodule.utils import get_available_func, get_available_mod, get_available_mod_func, get_config_mod, \
    get_func_mod, list_mod_instance, load_mod
from module.logger import logger, set_file_logger, set_func_logger
from module.webui.preview_sampler import PreviewSampler
from module.webui.setting import State

# Seconds a sampled frame keeps priority over task screenshots.
PREVIEW_SAMPLER_FRESH = 3.0

# ProcessManager.start_checked() results
START_STARTED = 'started'
START_RUNNING = 'running'
START_GONE = 'gone'
START_CANCELLED = 'cancelled'


class ProcessManager:
    _processes: Dict[str, "ProcessManager"] = {}
    # get_manager 的 check-then-act 必须加锁：后端启动时编排器线程与
    # restart_processes 会并发调用，否则同一实例名可能创建出两个 manager，
    # 后写入的空对象覆盖真正 fork 了实例进程的对象（表现为后端误判实例已停止）。
    _processes_lock = threading.Lock()

    def __init__(self, config_name: str = "nkas") -> None:
        self.config_name = config_name
        self._renderable_queue: queue.Queue[Tuple[int, ConsoleRenderable]] = State.manager.Queue()
        # Replay buffer entries are (levelno, renderable).  Retention is per
        # level class so a debug flood cannot push info/warn/error lines out
        # of the replay: the SPA filter defaults to info and would otherwise
        # show only a handful of rows after a page load or reconnect.
        self.renderables: List[Tuple[int, ConsoleRenderable]] = []
        self.renderables_max_length = 400
        self.renderables_max_total = self.renderables_max_length * 2
        # WebSocket consumers receive an independent bounded queue.  Keeping
        # these queues out of the logging thread's critical path preserves the
        # existing RichLog behaviour even when a browser is slow or closed.
        self._log_subscribers: List[queue.Queue] = []
        self._log_subscribers_lock = threading.Lock()
        # Preview frames published by the worker (JPEG bytes). The web process
        # drains this queue on a thread and keeps only the newest frame in
        # memory; nothing touches disk.
        self._preview_queue: queue.Queue = State.manager.Queue(maxsize=2)
        # Set while a Web UI viewer polls the preview; the worker only encodes
        # frames at full rate while it is set.
        self.preview_wanted = State.manager.Event()
        self.latest_preview: Tuple[float, bytes] = None
        self.preview_source = None
        self.latest_campaign = None
        self.campaign_revision = 0
        self._campaign_started_at = 0
        self.preview = PreviewSampler(self)
        self._process: Process = None
        # Keep a new worker behind any cleanup still running for its predecessor.
        self._lifecycle_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._request_generation = 0
        self._worker_stop = None
        self._display_thread = None
        # Bumped under the lifecycle lock whenever the instance is deleted or
        # renamed; see is_current().
        self.generation = 0
        self.thd_log_queue_handler: threading.Thread = None
        self.thd_preview_handler: threading.Thread = None

    @property
    def lifecycle_lock(self) -> threading.Lock:
        """
        Serializes start / stop / delete / rename of this instance. Web routes
        wait without blocking the event loop because a stop cleanup may hold
        the lock for seconds.
        """
        return self._lifecycle_lock

    def is_current(self, name: str, generation: int = None) -> bool:
        """
        Whether this manager still represents instance `name`. A request that
        waited for the lifecycle lock may hold a manager that was renamed
        meanwhile, while `name` now belongs to a newly created instance.

        Args:
            generation: `self.generation` seen before waiting; also detects a
                delete + recreate under the same name, which keeps the manager.
        """
        with self._processes_lock:
            registered = self._processes.get(name)
        if generation is not None and generation != self.generation:
            return False
        return self.config_name == name and registered is self

    def start(self, func, ev: threading.Event = None, config_name: str = None) -> bool:
        """
        Returns:
            bool: True if this call started a worker. See start_checked() for the reason otherwise.
        """
        return self.start_checked(func, ev, config_name) == START_STARTED

    def start_checked(self, func, ev: threading.Event = None, config_name: str = None) -> str:
        """
        Args:
            config_name: Instance the caller validated. A start that waited
                behind a rename or delete must not start something else.

        Returns:
            str: START_STARTED, START_RUNNING (a worker is already running), or
                START_GONE (renamed/deleted) or START_CANCELLED (superseded by a stop).
        """
        generation = self.generation
        with self._request_lock:
            request_generation = self._request_generation
        with self._lifecycle_lock:
            if generation != self.generation:
                return START_GONE
            return self._start_locked(func, ev, config_name, request_generation)

    def _start_locked(self, func, ev, config_name=None, request_generation=None) -> str:
        if State.config_migration_pending:
            logger.warning(f'Skip starting "{self.config_name}": configuration migration requires a restart')
            return START_CANCELLED
        if config_name is not None and not self.is_current(config_name):
            logger.warning(f'Skip starting "{config_name}": instance was renamed or replaced')
            return START_GONE
        if self.alive:
            return START_RUNNING
        if not os.path.exists(filepath_config(self.config_name, get_config_mod(self.config_name))):
            logger.warning(f'Skip starting "{self.config_name}": instance config no longer exists')
            return START_GONE
        from module.device.adb.virtual_display_session import sessions, serve_worker
        if self._display_thread is not None and self._display_thread.is_alive():
            self._worker_stop.set()
            self._display_thread.join(timeout=45)
            if self._display_thread.is_alive():
                raise RuntimeError('Previous virtual display request has not finished')
        for handler in (self.thd_log_queue_handler, self.thd_preview_handler):
            if handler is not None:
                handler.join(timeout=2)
                if handler.is_alive():
                    raise RuntimeError('Previous worker queue handler has not finished')
        sessions().prepare()
        if func is None:
            func = get_config_mod(self.config_name)
        stopped = Event()
        parent, child = Pipe()
        process = Process(
            target=ProcessManager.run_process,
            args=(self.config_name, func, self._renderable_queue, self._preview_queue,
                  ev, child, stopped, self.preview_wanted, State.ocr_server),
        )
        with self._request_lock:
            if request_generation is not None and request_generation != self._request_generation:
                parent.close()
                child.close()
                return START_CANCELLED
            self._worker_stop = stopped
            self._process = process
        self.preview_source = None
        self.latest_preview = None
        self.latest_campaign = None
        self.campaign_revision = 0
        self._campaign_started_at = time.time()
        # Queued frames belong to the previous worker even if it used the same display.
        while True:
            try:
                self._preview_queue.get_nowait()
            except queue.Empty:
                break
        try:
            process.start()
            sessions().track_worker(self.config_name, process.pid)
        except BaseException:
            stopped.set()
            if self.alive:
                process.kill()
                process.join(timeout=3)
            parent.close()
            raise
        finally:
            child.close()
        self._display_thread = threading.Thread(
            target=serve_worker, args=(parent, stopped, process.is_alive), daemon=True,
        )
        self._display_thread.start()
        self.start_log_queue_handler()
        self.start_preview_handler()
        return START_STARTED

    def start_log_queue_handler(self):
        if (
            self.thd_log_queue_handler is not None
            and self.thd_log_queue_handler.is_alive()
        ):
            return
        self.thd_log_queue_handler = threading.Thread(
            target=self._thread_log_queue_handler
        )
        self.thd_log_queue_handler.start()

    def start_preview_handler(self):
        if (
            self.thd_preview_handler is not None
            and self.thd_preview_handler.is_alive()
        ):
            return
        self.thd_preview_handler = threading.Thread(
            target=self._thread_preview_handler
        )
        self.thd_preview_handler.daemon = True
        self.thd_preview_handler.start()

    def _thread_preview_handler(self) -> None:
        while True:
            try:
                item = self._preview_queue.get(timeout=1)
            except queue.Empty:
                if not self.alive:
                    break
                continue
            except (EOFError, OSError):
                # Worker died and the queue pipe broke; keep the last frame.
                break
            source = self.preview_source if isinstance(self.preview_source, dict) else {}
            if isinstance(item, tuple) and len(item) == 2:
                item, source = item
                if isinstance(source, dict) and 'campaign' in source:
                    snapshot = source['campaign']
                    if snapshot and snapshot.get('captured_at', 0) >= self._campaign_started_at:
                        self.latest_campaign = snapshot
                        self.campaign_revision += 1
                else:
                    self.preview_source = source
            if isinstance(item, bytes):
                captured_at = source.get('captured_at') if isinstance(source, dict) else None
                self.latest_preview = (captured_at or time.time(), item)

    def current_preview(self, interval=1.0):
        """
        Renew the viewer lease and return the frame to show.

        A fresh sampled frame wins even if a task screenshot is newer, so the
        preview keeps one steady source (and one resolution when the sampler
        downscales); task frames cover non-virtual-display setups and sampler
        outages.

        Args:
            interval (float): The viewer's polling interval; the sampler runs at this cadence.

        Returns:
            tuple[float, bytes, str] | None: captured_at, JPEG, 'task' or 'sampler'
        """
        self.preview.touch(interval)
        sampled = self.preview.frame()
        fresh = max(PREVIEW_SAMPLER_FRESH, interval + 1)
        if sampled is not None and time.time() - sampled[0] <= fresh:
            return (*sampled, 'sampler')
        candidates = []
        if self.latest_preview is not None:
            candidates.append((*self.latest_preview, 'task'))
        if sampled is not None:
            candidates.append((*sampled, 'sampler'))
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])

    def request_stop(self):
        """Bind a stop to the worker present when the request is accepted."""
        with self._request_lock:
            self._request_generation += 1
            if self._worker_stop is not None:
                self._worker_stop.set()
            return self._process, self.config_name, self.generation

    def stop(self, request=None) -> bool:
        from module.device.adb.virtual_display_session import sessions
        process, name, generation = self.request_stop() if request is None else request
        with self._lifecycle_lock:
            if process is not self._process or name != self.config_name or generation != self.generation:
                return False
            was_alive = self.alive
            # Collect worker helpers before a cooperative exit can reparent them.
            children = self._worker_children() if was_alive else []
            if was_alive:
                process.join(timeout=2)
                if self.alive:
                    process.kill()
                    process.join(timeout=3)
                if self.alive:
                    raise RuntimeError(f'[{name}] Worker stop could not be confirmed')
                self._terminate_processes(children)
                self.renderables.append((logging.INFO, f'[{name}] exited. Reason: Manual stop\n'))
            sessions().forget_worker(name)
            if self._display_thread is not None:
                self._display_thread.join(timeout=45)
                if self._display_thread.is_alive():
                    raise RuntimeError('Virtual display startup cancellation is still pending')
            if was_alive:
                self._run_stop_cleanup()
            if self.thd_log_queue_handler is not None:
                self.thd_log_queue_handler.join(timeout=1)
            if self.thd_preview_handler is not None:
                self.thd_preview_handler.join(timeout=2)
        logger.info(f'[{name}] stopped; managed virtual display retained')
        return True

    def _worker_children(self) -> list:
        try:
            children = psutil.Process(self._process.pid).children(recursive=True)
        except (psutil.Error, OSError):
            return []
        # win 平台：游戏与启动器由实例进程 Popen 拉起，属于其子进程树，不能连带终止
        protected = self._win_protected_process_names()
        if protected:
            kept = []
            for child in children:
                try:
                    if child.name().lower() in protected:
                        continue
                except psutil.Error:
                    pass
                kept.append(child)
            children = kept
        return children

    @staticmethod
    def _terminate_processes(children) -> None:
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(children, timeout=3)
        for child in alive:
            try:
                child.kill()
            except psutil.Error:
                pass

    def _win_protected_process_names(self):
        """
        win 平台手动停止时需要保护的进程名（游戏本体与启动器，小写）。
        非 win 平台或读取失败时返回空集。
        直接读配置 JSON，避免在 webui 进程里 import win 设备模块带来的副作用。
        """
        from module.config.utils import filepath_config

        try:
            with open(filepath_config(self.config_name), encoding='utf-8') as f:
                data = json.load(f)
            if data.get('NKAS', {}).get('Client', {}).get('Platform') != 'win':
                return set()
            info = data.get('PCClient', {}).get('PCClientInfo', {})
            client = info.get('Client', 'intl')
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f'[{self.config_name}] Failed to read PC client config: {e}')
            return set()
        # 默认值与 module/device/win/app_control.py 的 GAME_/LAUNCHER_PROCESS 保持一致
        defaults = {
            'intl': ('nikke.exe', 'nikke_launcher.exe'),
            'hmt': ('nikke.exe', 'nikke_launcher_hmt.exe'),
        }
        default_game, default_launcher = defaults.get(client, defaults['intl'])
        return {
            str(info.get('GameProcessName') or default_game).lower(),
            str(info.get('LauncherProcessName') or default_launcher).lower(),
        }

    def _physical_device_context(self):
        """
        读取真机配置，返回 (physical, serial)。
        非真机模式、serial 无效或读取失败时返回 (None, None)。
        直接读配置 JSON，避免在 webui 进程里实例化 NikkeConfig 带来的副作用。
        """
        from module.config.utils import filepath_config

        try:
            with open(filepath_config(self.config_name), encoding='utf-8') as f:
                data = json.load(f)
            emulator = data.get('Emulator', {})
            physical = emulator.get('PhysicalDevice', {})
            if not physical.get('Enable', False):
                return None, None
            serial = str(emulator.get('Emulator', {}).get('Serial', ''))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f'[{self.config_name}] Failed to read physical device config: {e}')
            return None, None
        if not serial or serial == 'auto':
            return None, None
        return physical, serial

    @staticmethod
    def _find_adb() -> str:
        adb = State.deploy_config.AdbExecutable.replace('\\', '/')
        if not os.path.exists(adb):
            adb = next((f for f in [
                './bin/adb/adb.exe',
                './toolkit/Lib/site-packages/adbutils/binaries/adb.exe',
                '/usr/bin/adb',
            ] if os.path.exists(f)), 'adb')
        return adb

    def _restore_physical_device_resolution(self) -> None:
        """
        真机模式停止实例时恢复设备分辨率（wm size reset）。
        实例进程被 kill 时其 atexit 不会执行，所以由 webui 进程兜底。
        """
        physical, serial = self._physical_device_context()
        if not physical:
            return
        if physical.get('VirtualDisplay', False):
            return
        if not physical.get('AutoRestoreResolution', True):
            return

        adb = self._find_adb()

        try:
            result = subprocess.run(
                [adb, '-s', serial, 'shell', 'wm', 'size', 'reset'],
                timeout=10, capture_output=True,
            )
            result2 = subprocess.run(
                [adb, '-s', serial, 'shell', 'wm', 'density', 'reset'],
                timeout=10, capture_output=True,
            )
            if result.returncode == 0 and result2.returncode == 0:
                self.renderables.append(
                    (logging.INFO, f"[{self.config_name}] Physical device resolution restored (wm size reset)\n")
                )
            else:
                logger.warning(
                    f'[{self.config_name}] wm size reset failed: {result.stderr!r}, '
                    f'run `adb -s {serial} shell wm size reset` manually'
                )
        except (subprocess.TimeoutExpired, OSError) as e:
            logger.warning(
                f'[{self.config_name}] Failed to restore resolution: {e}, '
                f'run `adb -s {serial} shell wm size reset` manually'
            )

    def _run_stop_cleanup(self) -> None:
        """手动停止实例后，由 Web UI 代为恢复显示和窗口状态。

        实例进程被直接终止时不会执行退出清理。这里复位真机分辨率，或为 PC 实例
        还原屏幕方向、关闭自动管理的 VDD 并在拓扑稳定后还原游戏窗口。
        """
        # 真机清理只读配置 JSON，不实例化 NikkeConfig，避免 win 提前返回把它跳过
        self._restore_physical_device_resolution()
        try:
            from module.config.config import NikkeConfig
            config = NikkeConfig(self.config_name, task=None)
        except Exception as e:
            logger.warning(f'Failed to load config for stop cleanup: {e}')
            return
        if config.Client_Platform != 'win':
            return
        rotated = False
        vdd_stopping = False
        if config.PCClient_ScreenRotate:
            # 实例进程被 kill，内存里回填的屏幕序号不会带过来；此刻 VDD 仍开着，
            # 先按 VddType 重新解析一次，解析失败时不能用旧序号旋转实体屏
            screen_n = config.PCClient_ScreenNumber
            if config.Vdd_VddScreen:
                try:
                    from module.device.win.vdd import vdd_find_screen_n
                    resolved = vdd_find_screen_n(config)
                except Exception as e:
                    resolved = None
                    logger.warning(f'Failed to resolve VDD screen index on stop: {e}')
                if resolved is not None:
                    screen_n = resolved
                else:
                    screen_n = None
                    logger.warning('VDD screen not resolved on stop; skipping screen orientation restoration')
            if screen_n is not None:
                try:
                    from module.device.win.game_control import WinClient
                    rotated = True
                    WinClient.screen_rotate(screen_n)
                except Exception as e:
                    logger.warning(f'Failed to restore screen orientation on stop: {e}')
        if config.Vdd_VddScreen and config.Vdd_VddAutoManage:
            try:
                from module.device.win.vdd import vdd_auto_stop
                vdd_stopping = True
                vdd_auto_stop(config)
            except Exception as e:
                logger.warning(f'Failed to disable VDD screen on stop: {e}')
        if config.PCClient_AutoRestoreResolution:
            try:
                from module.device.win.window_restore import restore_window_state_after_display_cleanup

                restore_window_state_after_display_cleanup(
                    config, self.config_name, vdd_stopping=vdd_stopping, rotated=rotated
                )
            except Exception as e:
                logger.warning(f'Failed to restore game window geometry on stop: {e}')

    def _thread_log_queue_handler(self) -> None:
        while self.alive:
            try:
                item = self._renderable_queue.get(timeout=1)
            except queue.Empty:
                continue
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], int):
                levelno, log = item
            else:
                # Legacy producers put bare renderables; treat them as
                # non-debug so a debug flood cannot evict them.
                levelno, log = logging.INFO, item
            self.renderables.append((levelno, log))
            self._trim_renderables()
            self._publish_log(log)
        logger.info("End of log queue handler loop")

    def _trim_renderables(self) -> None:
        # Evict the oldest entry of whichever level class is over its limit;
        # debug and non-debug lines each keep the last renderables_max_length
        # entries.  The SPA live buffer applies the same rule.
        if len(self.renderables) <= self.renderables_max_total:
            return
        debug_count = sum(1 for levelno, _ in self.renderables if levelno <= logging.DEBUG)
        while len(self.renderables) > self.renderables_max_total:
            evict_debug = debug_count > self.renderables_max_length
            for index, (levelno, _) in enumerate(self.renderables):
                if (levelno <= logging.DEBUG) == evict_debug:
                    del self.renderables[index]
                    if evict_debug:
                        debug_count -= 1
                    break
            else:
                break

    def replay_renderables(self) -> List[ConsoleRenderable]:
        return [log for _, log in self.renderables]

    def subscribe_log(self) -> queue.Queue:
        """Return a bounded queue which receives new rendered log entries."""
        subscriber = queue.Queue(maxsize=self.renderables_max_length)
        with self._log_subscribers_lock:
            self._log_subscribers.append(subscriber)
        return subscriber

    def unsubscribe_log(self, subscriber: queue.Queue) -> None:
        with self._log_subscribers_lock:
            try:
                self._log_subscribers.remove(subscriber)
            except ValueError:
                pass

    def _publish_log(self, log: ConsoleRenderable) -> None:
        with self._log_subscribers_lock:
            subscribers = list(self._log_subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(log)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                except queue.Empty:
                    pass
                try:
                    subscriber.put_nowait(log)
                except queue.Full:
                    # A concurrent consumer may have filled it again; dropping
                    # one incremental line is preferable to blocking logs.
                    pass

    @property
    def alive(self) -> bool:
        if self._process is not None:
            return self._process.is_alive()
        else:
            return False

    @property
    def state(self) -> int:
        if self.alive:
            return 1
        elif len(self.renderables) == 0:
            return 2
        else:
            console = Console(no_color=True)
            with console.capture() as capture:
                console.print(self.renderables[-1][1])
            s = capture.get().strip()
            if s.endswith("Reason: Manual stop"):
                return 2
            elif s.endswith("Reason: Finish"):
                return 2
            elif s.endswith("Reason: Update"):
                return 4
            else:
                return 3

    @classmethod
    def get_manager(cls, config_name: str) -> "ProcessManager":
        """
        Create a new nkas if not exists.
        """
        with cls._processes_lock:
            if config_name not in cls._processes:
                cls._processes[config_name] = ProcessManager(config_name)
            return cls._processes[config_name]

    @classmethod
    def rename_process(cls, name: str, new_name: str) -> None:
        """Re-key an existing manager after an instance rename; no-op when no
        manager exists for the old name (the instance was never started)."""
        with cls._processes_lock:
            manager = cls._processes.pop(name, None)
            if manager is not None:
                manager.config_name = new_name
                cls._processes[new_name] = manager

    @staticmethod
    def run_process(
        config_name, func: str, q: queue.Queue, pq: queue.Queue, e: threading.Event = None,
        display_pipe=None, worker_stop=None, preview_wanted: threading.Event = None, ocr_server=None,
    ) -> None:
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--electron", action="store_true", help="Runs by electron client."
        )
        args, _ = parser.parse_known_args()
        State.electron = args.electron

        # Setup logger
        set_file_logger(name=config_name)
        if State.electron:
            # https://github.com/LmeSzinc/AzurLaneAutoScript/issues/2051
            logger.info("Electron detected, remove log output to stdout")
            from module.logger import console_hdlr
            logger.removeHandler(console_hdlr)
        set_func_logger(func=q.put)
        set_preview_queue(pq, preview_wanted)

        from module.ocr.models import set_shared_ocr_server
        set_shared_ocr_server(ocr_server)

        from module.config.config import NikkeConfig

        from module.device.adb.virtual_display_session import configure_worker
        configure_worker(display_pipe, worker_stop)
        class StopEvents:
            def is_set(self):
                return (worker_stop is not None and worker_stop.is_set()) or (e is not None and e.is_set())
        stop_events = StopEvents()
        NikkeConfig.stop_event = stop_events
        try:
            # Run nkas
            if func == "nkas":
                from main import NikkeAutoScript

                NikkeAutoScript.stop_event = stop_events
                NikkeAutoScript(config_name=config_name).loop()
            elif func in get_available_func():
                from main import NikkeAutoScript

                NikkeAutoScript.stop_event = stop_events
                NikkeAutoScript(config_name=config_name).run_once(inflection.underscore(func), skip_first_screenshot=True)
            elif func in get_available_mod():
                mod = load_mod(func)

                mod.set_stop_event(stop_events)
                mod.loop(config_name)
            elif func in get_available_mod_func():
                getattr(load_mod(get_func_mod(func)), inflection.underscore(func))(config_name)
            else:
                logger.critical(f"No function matched: {func}")
            logger.info(f"[{config_name}] exited. Reason: Finish\n")
        except Exception as e:
            logger.exception(e)
        finally:
            if worker_stop is not None:
                worker_stop.set()
            if display_pipe is not None:
                display_pipe.close()
            # 单次工具或初始化失败也可能持有句柄；退出时兜底清理，被 kill 时由系统回收。
            if os.name == 'nt':
                try:
                    from module.device.win.virtual_mouse.driver_mouse import close_shared_mouse
                    from module.device.win.virtual_mouse.input import release_scheme_mutex
                    try:
                        close_shared_mouse()
                    finally:
                        release_scheme_mutex()
                except Exception as exc:
                    logger.warning(f'Failed to release virtual mouse resources: {exc}')

    @classmethod
    def running_instances(cls) -> List["ProcessManager"]:
        l = []
        for process in cls._processes.values():
            if process.alive:
                l.append(process)
        return l

    @staticmethod
    def restart_processes(
        instances: List[Union["ProcessManager", str]] = None, ev: threading.Event = None
    ):
        """
        After update and reload, or failed to perform an update,
        restart all nkas that running before update
        """
        logger.hr("Restart nkas")

        # Load MOD_CONFIG_DICT
        list_mod_instance()

        if instances is None:
            instances = []

        _instances = set()

        for instance in instances:
            if isinstance(instance, str):
                _instances.add(ProcessManager.get_manager(instance))
            elif isinstance(instance, ProcessManager):
                _instances.add(instance)

        try:
            with open("./config/reloadnkas", mode="r") as f:
                for line in f.readlines():
                    line = line.strip()
                    _instances.add(ProcessManager.get_manager(line))
        except FileNotFoundError:
            pass

        for process in _instances:
            logger.info(f"Starting [{process.config_name}]")
            process.start(func=get_config_mod(process.config_name), ev=ev)

        try:
            os.remove("./config/reloadnkas")
        except:
            pass
        logger.info("Start nkas complete")
