import atexit
import collections
import hashlib
import os
import queue
import re
import socket
import struct
import subprocess
import threading
import time
import zlib

import numpy as np

from module.device.adb.method.utils import ImageTruncated
from module.exception import RequestHumanTakeover
from module.logger import logger

SCREEN_CAPTURE_JAR_LOCAL = './bin/screen_capture/nkas-sc-server.jar'
SCREEN_CAPTURE_COMMAND = b'FRAME\n'
SCREEN_CAPTURE_MAX_PAYLOAD = 32 * 1024 * 1024
SCREEN_CAPTURE_MAX_ERROR_BYTES = 64 * 1024
SCREEN_CAPTURE_START_TIMEOUT = 15.0

_ACTIVE_SERVERS = {}
_ACTIVE_SERVERS_LOCK = threading.Lock()
_INSTANCE_LOCK_INIT = threading.Lock()
_ATEXIT_REGISTERED = False
_REMOTE_JAR_PATH = None


def _remote_jar_path():
    """
    按 JAR 内容哈希生成远端缓存路径，避免覆盖其他会话正在使用的同名文件或误读旧版本。
    """
    global _REMOTE_JAR_PATH
    if _REMOTE_JAR_PATH is None:
        with open(SCREEN_CAPTURE_JAR_LOCAL, 'rb') as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:12]
        _REMOTE_JAR_PATH = f'/data/local/tmp/nkas-sc-server-{digest}.jar'
    return _REMOTE_JAR_PATH


def _stop_server_state(state):
    """
    清理单个服务端进程及其 ADB 端口转发，尽力关闭不抛异常。

    先关闭 stdin 触发设备端 EOF 看门狗自行退出，超时后再终止本地 adb 客户端并移除转发。
    不清理远端哈希 JAR 缓存（仅数 KB），避免影响同设备其它并发会话。
    """
    proc = state.get('proc')
    if proc is not None and proc.stdin is not None:
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    local_port = state.get('local_port')
    if local_port is not None:
        try:
            subprocess.run(
                [state['adb_binary'], '-s', str(state['serial']), 'forward', '--remove', f'tcp:{local_port}'],
                capture_output=True, timeout=5,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _stop_all_screen_capture_servers():
    """
    进程正常退出时的统一清理回调，关闭本进程启动过的所有 ScreenCapture 服务端。
    """
    with _ACTIVE_SERVERS_LOCK:
        states = list(_ACTIVE_SERVERS.values())
        _ACTIVE_SERVERS.clear()
    for state in states:
        _stop_server_state(state)


def _recv_exact(stream, size):
    """
    从 TCP 流精确读取指定字节数，提前断开或 EOF 时抛 ImageTruncated。
    """
    data = bytearray()
    while len(data) < size:
        chunk = stream.recv(size - len(data))
        if not chunk:
            raise ImageTruncated('ScreenCapture connection closed while reading frame')
        data.extend(chunk)
    return bytes(data)


class ScreenCaptureMethod:
    """
    安卓 17（API 37）原生 ScreenCapture 截图 mixin。

    依赖宿主对象提供 adb_binary、serial、adb_push()、adb_command()；不改变 DroidCast 进程与文件。
    服务端绑定设备 127.0.0.1 随机端口，通过 adb forward 通信，每帧独立短连接避免错帧污染。
    """

    def _get_screen_capture_lock(self):
        """
        获取当前实例的串行截图锁，惰性创建且线程安全。
        """
        with _INSTANCE_LOCK_INIT:
            lock = getattr(self, '_screen_capture_lock', None)
            if lock is None:
                lock = threading.RLock()
                self._screen_capture_lock = lock
            return lock

    def _ensure_screen_capture_server(self):
        """
        确保本实例对应的 ScreenCapture 服务端已启动并完成端口转发；已存活时直接复用。

        启动失败或超时会清理半成品进程与转发，并抛出带服务端日志摘要的 RuntimeError。
        """
        global _ATEXIT_REGISTERED
        state = getattr(self, '_sc_server_state', None)
        if state is not None and state['proc'].poll() is None:
            return state
        self._stop_screen_capture_server()

        local_jar = os.path.abspath(SCREEN_CAPTURE_JAR_LOCAL)
        if not os.path.isfile(local_jar):
            raise RuntimeError(f'ScreenCapture server jar missing: {local_jar}')
        remote_jar = _remote_jar_path()
        self.adb_push(local_jar, remote_jar)

        display_id = 0
        proc = subprocess.Popen(
            [
                self.adb_binary, '-s', str(self.serial), 'shell',
                f'CLASSPATH={remote_jar} app_process / com.nkas.screencap.Server {display_id}',
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        lines = collections.deque(maxlen=60)
        q = queue.Queue()

        def pump():
            try:
                for line in iter(proc.stdout.readline, b''):
                    text = line.decode('utf-8', errors='replace').rstrip('\r\n')
                    lines.append(text)
                    q.put(text)
            except (OSError, ValueError):
                pass
            finally:
                q.put(None)

        threading.Thread(target=pump, daemon=True, name='nkas-sc-log-reader').start()

        temp_state = {'proc': proc, 'local_port': None, 'adb_binary': self.adb_binary, 'serial': self.serial}
        try:
            ready = None
            deadline = time.time() + SCREEN_CAPTURE_START_TIMEOUT
            while time.time() < deadline:
                try:
                    text = q.get(timeout=max(0.1, deadline - time.time()))
                except queue.Empty:
                    break
                if text is None:
                    break
                if 'NKAS_SC_READY' in text:
                    ready = text
                    break
            if ready is None:
                tail = ' | '.join(list(lines)[-15:])
                raise RuntimeError(f'ScreenCapture server failed to start: {tail}')

            port_match = re.search(r'\bport=(\d+)', ready)
            pid_match = re.search(r'\bpid=(-?\d+)', ready)
            if not port_match:
                raise RuntimeError(f'ScreenCapture invalid READY line: {ready}')
            device_port = int(port_match.group(1))
            pid = int(pid_match.group(1)) if pid_match else -1

            forward_out = self.adb_command(['forward', 'tcp:0', f'tcp:{device_port}'], timeout=10)
            if isinstance(forward_out, bytes):
                forward_out = forward_out.decode('utf-8', errors='replace')
            local_match = re.search(r'(\d+)', forward_out or '')
            if not local_match:
                raise RuntimeError(f'ScreenCapture adb forward failed: {forward_out!r}')
            local_port = int(local_match.group(1))

            state = {
                'proc': proc,
                'pid': pid,
                'local_port': local_port,
                'device_port': device_port,
                'adb_binary': self.adb_binary,
                'serial': self.serial,
            }
            temp_state = state
            self._sc_server_state = state
            with _ACTIVE_SERVERS_LOCK:
                _ACTIVE_SERVERS[id(state)] = state
                if not _ATEXIT_REGISTERED:
                    _ATEXIT_REGISTERED = True
                    atexit.register(_stop_all_screen_capture_servers)
            logger.info(f'ScreenCapture server started: display={display_id}, pid={pid}, forward_port={local_port}')
            return state
        except Exception as e:
            logger.warning(f'ScreenCapture server init failed, cleaning up: {e}')
            _stop_server_state(temp_state)
            raise

    def _stop_screen_capture_server(self):
        """
        停止当前实例的 ScreenCapture 服务端并移除端口转发；未启动时安全返回。
        """
        state = getattr(self, '_sc_server_state', None)
        self._sc_server_state = None
        if state is not None:
            with _ACTIVE_SERVERS_LOCK:
                _ACTIVE_SERVERS.pop(id(state), None)
            _stop_server_state(state)

    def screenshot_screen_capture(self):
        """
        通过安卓 17 原生 ScreenCapture 服务截取主屏画面并返回 RGB ndarray。

        输出尺寸为设备当前 display 尺寸（物理机非虚拟屏模式通常为 720×1280，由上层校验）。
        单次连接/解码失败会重启本方法对应的服务端重试，最多 3 次；持续失败抛 RequestHumanTakeover，
        不自动切换到 ADB 或 DroidCast，也不触碰设备上的 DroidCast 进程。
        """
        with self._get_screen_capture_lock():
            last_error = None
            for trial in range(3):
                try:
                    state = self._ensure_screen_capture_server()
                    with socket.create_connection(('127.0.0.1', state['local_port']), timeout=10) as stream:
                        stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        stream.sendall(SCREEN_CAPTURE_COMMAND)
                        header = _recv_exact(stream, 12)
                        width, height, size = struct.unpack('>III', header)
                        if width <= 0 or height <= 0:
                            err_bytes = _recv_exact(stream, size) if 0 < size <= SCREEN_CAPTURE_MAX_ERROR_BYTES else b''
                            raise ImageTruncated(
                                f'ScreenCapture server error: {err_bytes.decode("utf-8", errors="replace")}'
                            )
                        if size == 0 or size > SCREEN_CAPTURE_MAX_PAYLOAD:
                            raise ImageTruncated(f'ScreenCapture invalid payload size: {size}')
                        payload = _recv_exact(stream, size)

                    raw = zlib.decompress(payload)
                    if len(raw) != width * height * 3:
                        raise ImageTruncated(f'ScreenCapture decompressed size mismatch: {len(raw)} != {width * height * 3}')
                    return np.frombuffer(raw, np.uint8).reshape((height, width, 3)).copy()
                except (OSError, RuntimeError, ValueError, zlib.error, ImageTruncated) as e:
                    last_error = e
                    logger.warning(f'ScreenCapture screenshot failed ({trial + 1}/3): {e}')
                    self._stop_screen_capture_server()
                    if trial < 2:
                        time.sleep(0.3)
            raise RequestHumanTakeover(f'ScreenCapture screenshot failed after 3 attempts: {last_error}')
