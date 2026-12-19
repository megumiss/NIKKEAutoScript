"""资源仓库（章节地图、模型与迷失地区等运行数据）的本地同步与按模块管理。

本地副本固定在 data/resources，布局与远端仓库一致：version.json 记录整体版本与各类数据的版本，
maps/ 与 models/campaign/ 存放自动推图数据，lost-sector/ 存放迷失地区攻略与地图资源。
更新源为 Mirror酱时按完整包或增量包统一同步全部资源；更新源为 Git 时支持按功能模块稀疏检出
（sparse-checkout + partial clone 按需拉取）与单独卸载；无 Git 时退化为下载 GitHub 分支完整压缩包。
同步在后台线程执行，界面轮询状态。
"""

import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from deploy.mirrorchyan import RESOURCE_RID, MirrorError, download, latest, read_cdk
from module.campaign.map.paths import RESOURCE_CONFIG_FILE, RESOURCE_ROOT
from module.config.config_generated import GeneratedConfig
from module.logger import logger
from module.webui.setting import State

STATE_FILE = '.resource_state.json'
VERSION_FILE = 'version.json'
DEFAULT_BRANCHES = ('main', 'master')
CHECK_CACHE_SECONDS = 60
GITHUB_URL = re.compile(r'^https?://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$')
SYNC_ERRORS = (OSError, subprocess.SubprocessError, ValueError, zipfile.BadZipFile)

DEFAULT_REPOSITORY_OPTIONS = (
    'https://github.com/megumiss/NIKKEAutoScriptResource',
    'https://git.megumiss.top/megumiss/NIKKEAutoScriptResource',
    'https://gitee.com/megumiss/NIKKEAutoScriptResource',
)

RESOURCE_MODULES = (
    {
        'key': 'campaign',
        'paths': ('maps', 'models/campaign'),
        'version_keys': ('maps', 'models'),
        'check_paths': ('maps', 'models/campaign/bundle.json'),
        'approx_size_mb': 70,
    },
    {
        'key': 'lost-sector',
        'paths': ('lost-sector',),
        'version_keys': ('lost-sector',),
        'check_paths': ('lost-sector/catalog.json',),
        'approx_size_mb': 23,
    },
)
RESOURCE_MODULE_MAP = {item['key']: item for item in RESOURCE_MODULES}


def _path_size(target: Path) -> int:
    """递归统计文件或目录占用的字节数；不存在或中途被替换时安全返回 0。"""
    if not target.exists():
        return 0
    if target.is_file():
        try:
            return target.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [target]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _check_path_ready(rel_path: str) -> bool:
    """判断资源模块的关键校验路径是否实际存在且非空。"""
    target = RESOURCE_ROOT / rel_path
    if not target.exists():
        return False
    if target.is_file():
        return True
    try:
        with os.scandir(target) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


class ResourceManager:
    """进程内唯一的资源仓库管理器：查询版本、按模块稀疏同步或卸载本地副本。

    状态（state/error/log/active_modules）要被界面轮询和同步线程同时读写，统一用 self.lock 保护；
    同步本体在 daemon 线程里跑，调用方只能通过 status 观察进度，不要直接 join。
    远端信息有 CHECK_CACHE_SECONDS 的缓存，避免界面轮询把远端打满。
    """

    def __init__(self):
        """初始化同步状态与日志缓冲；真正的目录检查推迟到首次 status/同步时。"""
        self.lock = threading.Lock()
        self.state = 'idle'
        self.error = ''
        self.log = []
        self.remote = None
        self.thread = None
        self.active_modules = []

    @property
    def use_mirror(self):
        """是否按部署页的统一更新源使用 Mirror酱同步资源。"""
        return getattr(State.deploy_config, 'UpdateSource', 'git') == 'mirrorchyan'

    def configured_repository(self, fallback=None):
        """读取全局资源仓库地址，未配置时回退到调用方传入值或默认仓库地址。"""
        if RESOURCE_CONFIG_FILE.is_file():
            try:
                saved = json.loads(RESOURCE_CONFIG_FILE.read_text(encoding='utf-8'))
                value = str(saved.get('repository') or '').strip()
                if value:
                    return value
            except (OSError, ValueError):
                pass
        if fallback is not None and str(fallback).strip():
            return str(fallback).strip()
        return str(GeneratedConfig.CampaignSettings_ResourceRepository).strip()

    def set_repository(self, repository):
        """持久化全局资源仓库地址并清空远端版本缓存，卸载全部资源时不会丢失。"""
        value = str(repository or '').strip()
        if not value or not re.match(r'^(https?://|git@)', value):
            raise ValueError('资源仓库地址必须以 http://、https:// 或 git@ 开头。')
        RESOURCE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {'repository': value}
        RESOURCE_CONFIG_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        with self.lock:
            self.remote = None
        return value

    @staticmethod
    def _mirror_version(data):
        """读取 Mirror酱版本并去掉发布标签的 `v` 前缀，与 version.json 保持同一格式。"""
        version = data['version_name']
        version = version[1:] if version.startswith('v') else version
        if not version:
            raise MirrorError('Mirror酱响应缺少有效的资源版本。')
        return version

    def _mirror_latest(self, current_version=None):
        """按本地版本查询不分平台的资源包，由服务端选择增量包或完整包。

        Mirror 发布标签带 `v`，本地 version.json 不带；查询时必须恢复原格式才能命中增量。
        CDK 只用于本次请求，不写入远端缓存或同步状态。
        """
        if current_version and not current_version.startswith('v'):
            current_version = f'v{current_version}'
        return latest(RESOURCE_RID, current_version=current_version or '', cdk=read_cdk(State.deploy_config.file))

    def git_executable(self):
        """优先使用部署配置里的 git，不存在时退回 PATH 上的 git；都没有则返回 None。"""
        try:
            configured = State.deploy_config.filepath('GitExecutable')
        except (KeyError, TypeError, AttributeError):
            configured = None
        if configured and os.path.exists(configured):
            return configured
        return shutil.which('git')

    def git_options(self):
        """复用主项目部署配置的代理与 SSL 设置，返回插在 git 子命令前的 -c 选项。

        用 `-c` 临时覆盖而不是写进资源仓库的 .git/config：同步目录随时可能被整体替换，
        写进配置的设置会跟着丢，而且不该影响用户自己的 git 环境。
        """
        options = []
        proxy = getattr(State.deploy_config, 'GitProxy', None)
        if proxy:
            options += ['-c', f'http.proxy={proxy}', '-c', f'https.proxy={proxy}']
        if getattr(State.deploy_config, 'SSLVerify', True) is False:
            options += ['-c', 'http.sslVerify=false']
        return options

    def _log(self, message):
        """记录一条同步进度，同时进日志文件和界面可读的环形缓冲。

        缓冲只保留最近 50 条，避免长时间下载把内存撑大；界面轮询最近日志展示同步进度。
        """
        logger.info(f'[Resource] {message}')
        with self.lock:
            self.log.append(message)
            del self.log[:-50]

    @staticmethod
    def _run(args, timeout, cwd=None):
        """执行一条外部命令并返回 stdout，非零退出码一律转成带末行错误信息的 ValueError。

        取 stderr/stdout 的最后一行是因为 git 的实际原因通常在末行，前面都是进度输出。
        Windows 上加 CREATE_NO_WINDOW，否则每条 git 命令都会闪一个控制台窗口。
        超时由调用方按操作量级给：ls-remote 几十秒，克隆和下载需要上千秒。
        """
        completed = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip().splitlines()
            label = args[-2] if len(args) > 2 else ''
            raise ValueError(f'{Path(args[0]).name} {label} 失败：{detail[-1] if detail else completed.returncode}')
        return completed.stdout

    # ---- 模块校验与本地信息 ----
    @staticmethod
    def _normalize_modules(modules):
        """校验并按固定注册顺序去重模块键列表；含未知模块键时抛 ValueError。"""
        if modules is None:
            return None
        if not isinstance(modules, (list, tuple, set)):
            raise ValueError('modules 参数必须是字符串列表。')
        unknown = [key for key in modules if key not in RESOURCE_MODULE_MAP]
        if unknown:
            raise ValueError(f'未知资源模块：{", ".join(str(x) for x in unknown)}')
        selected = set(modules)
        return [item['key'] for item in RESOURCE_MODULES if item['key'] in selected]

    @staticmethod
    def _inspect_modules(components_meta):
        """按磁盘文件实际存在性检查各资源模块的安装状态、版本、元数据与磁盘占用。"""
        modules = {}
        installed_modules = []
        total_size = 0
        for item in RESOURCE_MODULES:
            key = item['key']
            installed = all(_check_path_ready(rel) for rel in item['check_paths'])
            version = None
            meta = {}
            for vkey in item['version_keys']:
                entry = components_meta.get(vkey) if isinstance(components_meta, dict) else None
                if not isinstance(entry, dict):
                    continue
                if entry.get('version') and (version is None or str(entry['version']) > str(version)):
                    version = str(entry['version'])
                for mkey in ('chapters', 'levels', 'bundle_version'):
                    if mkey in entry:
                        meta[mkey] = entry[mkey]
                if 'roles' in entry and isinstance(entry['roles'], list):
                    meta['models'] = len(entry['roles'])
            size_bytes = sum(_path_size(RESOURCE_ROOT / rel) for rel in item['paths']) if installed else 0
            total_size += size_bytes
            if installed:
                installed_modules.append(key)
            modules[key] = {
                'key': key,
                'installed': installed,
                'version': version if installed else None,
                'paths': list(item['paths']),
                'full_paths': [str((RESOURCE_ROOT / rel).resolve()) for rel in item['paths']],
                'size_bytes': size_bytes,
                'approx_size_mb': item['approx_size_mb'],
                'meta': meta,
            }
        return modules, installed_modules, total_size

    def local(self):
        """本地资源副本的信息：整体版本、各模块安装状态与体积、来源分支与上次同步时间。

        以 version.json 是否存在作为「有本地资源」的判据，并结合磁盘文件逐模块校验实际安装情况，
        避免旧版全量副本缺少新模块或手工删目录后状态失真。
        """
        info = dict(
            path=str(RESOURCE_ROOT),
            exists=False,
            version=None,
            sha=None,
            branch=None,
            updated_at=None,
            synced_at=None,
            components={},
            source=None,
            mode=None,
            installed_modules=[],
            modules={},
            total_size_bytes=0,
        )
        version_file = RESOURCE_ROOT / VERSION_FILE
        components_meta = {}
        if version_file.is_file():
            info['exists'] = True
            try:
                data = json.loads(version_file.read_text(encoding='utf-8'))
                components_meta = data.get('components', {}) if isinstance(data.get('components'), dict) else {}
                info.update(
                    version=data.get('version'),
                    updated_at=data.get('updated_at'),
                    components=components_meta,
                )
            except (OSError, ValueError) as exc:
                info['error'] = f'version.json 无法读取：{exc}'

        state_file = RESOURCE_ROOT / STATE_FILE
        if state_file.is_file():
            try:
                saved = json.loads(state_file.read_text(encoding='utf-8'))
                info.update(
                    sha=saved.get('sha'),
                    branch=saved.get('branch'),
                    source=saved.get('source'),
                    synced_at=saved.get('synced_at'),
                    mode=saved.get('mode'),
                )
            except (OSError, ValueError):
                pass

        modules, installed_modules, total_size = self._inspect_modules(components_meta)
        info['modules'] = modules
        info['installed_modules'] = installed_modules
        info['total_size_bytes'] = total_size
        if info['exists'] and not info['mode']:
            all_installed = len(installed_modules) == len(RESOURCE_MODULES)
            info['mode'] = 'full' if all_installed else 'partial'
        return info

    def remote_info(self, force=False, repository=None):
        """按更新源查询指定仓库或 Mirror酱的版本；未指定仓库时使用全局资源仓库配置。"""
        repository = self.configured_repository(repository)
        mirror = self.use_mirror
        source = RESOURCE_RID if mirror else repository
        with self.lock:
            cached = self.remote
        if (
            cached
            and not force
            and cached.get('source') == source
            and time.time() - cached['checked_at'] < CHECK_CACHE_SECONDS
        ):
            return cached
        result = dict(
            repository=repository,
            source=source,
            checked_at=time.time(),
            sha=None,
            branch=None,
            version=None,
            error=None,
            method=None,
        )
        try:
            if mirror:
                result['method'] = 'mirrorchyan'
                result['version'] = self._mirror_version(self._mirror_latest())
            elif not repository:
                result['error'] = '未配置资源仓库地址。'
            else:
                git = self.git_executable()
                if git:
                    result['method'] = 'git'
                    output = self._run(
                        [
                            git,
                            *self.git_options(),
                            'ls-remote',
                            '--symref',
                            repository,
                            'HEAD',
                            *[f'refs/heads/{name}' for name in DEFAULT_BRANCHES],
                        ],
                        timeout=60,
                    )
                    result.update(zip(('branch', 'sha'), self._parse_ls_remote(output)))
                else:
                    result['method'] = 'zip'
                    branch, data = self._fetch_remote_version(repository)
                    result.update(branch=branch, version=data.get('version'))
        except MirrorError as exc:
            result['error'] = str(exc)
        except SYNC_ERRORS as exc:
            result['error'] = f'无法访问资源仓库：{exc}'
        with self.lock:
            self.remote = result
        return result

    @staticmethod
    def _parse_ls_remote(output):
        """从 `ls-remote --symref` 的输出里解出（默认分支, 提交）。"""
        branch, heads = None, {}
        for line in output.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            if parts[0] == 'ref:' and parts[1].startswith('refs/heads/'):
                branch = parts[1][len('refs/heads/'):]
            elif parts[1].startswith('refs/heads/'):
                heads[parts[1][len('refs/heads/'):]] = parts[0]
        if branch is None:
            branch = next((name for name in DEFAULT_BRANCHES if name in heads), None)
        if branch is None or branch not in heads:
            raise ValueError('远端资源仓库没有可用分支（仓库可能为空）。')
        return branch, heads[branch]

    @staticmethod
    def _github_parts(repository):
        """从仓库地址里解出 (owner, name)，供拼接 raw 与压缩包下载地址使用。"""
        match = GITHUB_URL.match(repository)
        if not match:
            raise ValueError('没有可用的 git 时，只支持 GitHub 地址的资源仓库。')
        return match.group(1), match.group(2)

    def _opener(self):
        """按部署配置构造带代理与 SSL 设置的 urllib opener。"""
        handlers = []
        proxy = getattr(State.deploy_config, 'GitProxy', None)
        if proxy and str(proxy).startswith('http'):
            handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
        if getattr(State.deploy_config, 'SSLVerify', True) is False:
            handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        return urllib.request.build_opener(*handlers)

    def _fetch_remote_version(self, repository):
        """没有 git 时，从 GitHub raw 读远端 version.json，返回（分支, 文档）。"""
        owner, name = self._github_parts(repository)
        opener = self._opener()
        last = None
        for branch in DEFAULT_BRANCHES:
            url = f'https://raw.githubusercontent.com/{owner}/{name}/{branch}/{VERSION_FILE}'
            try:
                with opener.open(url, timeout=30) as response:
                    return branch, json.loads(response.read().decode('utf-8'))
            except (OSError, ValueError) as exc:
                last = exc
        raise ValueError(f'读取远端 version.json 失败：{last}')

    def status(self, check=True, repository=None):
        """汇总本地、远端、模块安装情况与同步状态，供资源管理页和功能页展示。"""
        repository = self.configured_repository(repository)
        local = self.local()
        if check:
            remote = self.remote_info(repository=repository)
        else:
            with self.lock:
                remote = self.remote or {}
            source = RESOURCE_RID if self.use_mirror else repository
            if remote.get('source') != source:
                remote = {}
        up_to_date = None
        if local['exists'] and remote and not remote.get('error'):
            if remote.get('sha') and local.get('sha'):
                up_to_date = remote['sha'] == local['sha']
            elif remote.get('version') and local.get('version'):
                up_to_date = remote['version'] == local['version']
        if not local['exists'] or not local['installed_modules']:
            condition = 'missing'
        elif up_to_date is None:
            condition = 'unknown'
        else:
            condition = 'latest' if up_to_date else 'outdated'
        has_git = bool(self.git_executable())
        update_source = 'mirrorchyan' if self.use_mirror else 'git'
        with self.lock:
            return dict(
                state=self.state,
                syncing=self.state == 'syncing',
                condition=condition,
                local=local,
                remote=remote,
                error=self.error,
                log=list(self.log[-20:]),
                repository=repository,
                repository_options=list(DEFAULT_REPOSITORY_OPTIONS),
                git=has_git,
                update_source=update_source,
                can_selective=(not self.use_mirror) and has_git,
                module_order=[item['key'] for item in RESOURCE_MODULES],
                active_modules=list(self.active_modules),
            )

    # ---- 同步与卸载 ----
    def start_sync(self, repository=None, modules=None, mode='add'):
        """启动后台同步线程；已有同步在跑时返回 False 而不排队。

        modules 仅在 Git 更新源下用于按需稀疏检出：
        - mode='add'：在现有已装模块基础上追加下载指定模块并更新到远端最新；
        - mode='set'：精确同步指定的模块集合；
        - modules=None：若已有已装模块则更新当前已装集合，否则下载全部模块。
        Mirror酱与无 Git 压缩包模式始终执行全量/增量统一同步。
        """
        normalized = self._normalize_modules(modules)
        if mode not in ('add', 'set'):
            raise ValueError(f'不支持的同步模式：{mode}')
        target_repo = self.configured_repository(repository)
        with self.lock:
            if self.state == 'syncing':
                return False
            self.state, self.error, self.log = 'syncing', '', []
            self.active_modules = list(normalized) if normalized else []
            self.thread = threading.Thread(
                target=self._sync,
                args=(target_repo, normalized, mode),
                name='resource-sync',
                daemon=True,
            )
            self.thread.start()
        return True

    def _resolve_target_modules(self, requested, mode):
        """在后台线程内结合当前磁盘已装状态计算 Git 模式本次需要检出的模块列表。"""
        all_keys = [item['key'] for item in RESOURCE_MODULES]
        installed = self.local()['installed_modules']
        if requested is None:
            return installed if installed else all_keys
        if mode == 'set':
            return requested if requested else all_keys
        merged = set(installed) | set(requested)
        return [key for key in all_keys if key in merged]

    def _sync(self, repository=None, modules=None, mode='add'):
        """同步线程主体：按更新源选择 Mirror酱统一包、Git 稀疏按需检出或 GitHub 完整压缩包。"""
        try:
            self._log('开始同步资源…')
            remote = self.remote_info(force=True, repository=repository)
            if remote.get('error'):
                raise ValueError(remote['error'])
            RESOURCE_ROOT.parent.mkdir(parents=True, exist_ok=True)
            if remote['method'] == 'mirrorchyan':
                with self.lock:
                    self.active_modules = [item['key'] for item in RESOURCE_MODULES]
                self._sync_with_mirror()
                self._write_state(
                    f'mirrorchyan:{RESOURCE_RID}',
                    None,
                    None,
                    mode='mirrorchyan',
                    installed_modules=[item['key'] for item in RESOURCE_MODULES],
                )
            else:
                branch = remote.get('branch') or DEFAULT_BRANCHES[0]
                git = self.git_executable()
                if git:
                    target_modules = self._resolve_target_modules(modules, mode)
                    with self.lock:
                        self.active_modules = list(target_modules)
                    sha = self._sync_with_git(git, remote['repository'], branch, target_modules)
                    sync_mode = 'git-full' if len(target_modules) == len(RESOURCE_MODULES) else 'git-sparse'
                    self._write_state(
                        remote['repository'],
                        branch,
                        sha,
                        mode=sync_mode,
                        installed_modules=target_modules,
                    )
                else:
                    with self.lock:
                        self.active_modules = [item['key'] for item in RESOURCE_MODULES]
                    sha = self._sync_with_zip(remote['repository'], branch)
                    self._write_state(
                        remote['repository'],
                        branch,
                        sha,
                        mode='zip',
                        installed_modules=[item['key'] for item in RESOURCE_MODULES],
                    )
            self._log('资源同步完成。')
            with self.lock:
                self.state, self.remote, self.active_modules = 'finish', None, []
        except MirrorError as exc:
            logger.warning(f'[Resource] Mirror酱同步失败：{exc}')
            with self.lock:
                self.state, self.error, self.active_modules = 'failed', str(exc), []
        except SYNC_ERRORS as exc:
            if self.use_mirror:
                logger.warning(f'[Resource] Mirror酱同步失败：{exc}')
            else:
                logger.exception(exc)
            with self.lock:
                self.state, self.error, self.active_modules = 'failed', str(exc), []

    def uninstall_modules(self, modules):
        """卸载指定资源模块并释放磁盘空间；全部卸载时直接清理 data/resources 目录。

        在 Git 仓库下同步更新 sparse-checkout 列表，确保后续更新不会把已卸载模块重新检出；
        在非 Git 副本下删除目录并将模式标记为 partial，保证切回 Mirror酱时拉取完整包补齐。
        """
        remove_list = self._normalize_modules(modules)
        if not remove_list:
            raise ValueError('请至少选择一个要卸载的资源模块。')
        with self.lock:
            if self.state == 'syncing':
                raise ValueError('资源同步正在进行，请稍后再卸载。')
        local = self.local()
        installed = local['installed_modules']
        remove_set = set(remove_list)
        remaining = [key for key in installed if key not in remove_set]
        if not remaining:
            if RESOURCE_ROOT.exists():
                shutil.rmtree(RESOURCE_ROOT)
            with self.lock:
                self.remote = None
            return self.status(check=False)

        git = self.git_executable()
        if git and (RESOURCE_ROOT / '.git').is_dir():
            remaining_paths = [p for key in remaining for p in RESOURCE_MODULE_MAP[key]['paths']]
            base = [git, *self.git_options(), '-C', str(RESOURCE_ROOT)]
            self._run([*base, 'sparse-checkout', 'init', '--cone'], timeout=60)
            self._run([*base, 'sparse-checkout', 'set', '--cone', *remaining_paths], timeout=120)

        for key in remove_list:
            for rel in RESOURCE_MODULE_MAP[key]['paths']:
                target = RESOURCE_ROOT / rel
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
            # 若移除 models/campaign 后父目录 models 为空，一并清理
            for rel in RESOURCE_MODULE_MAP[key]['paths']:
                parent = (RESOURCE_ROOT / rel).parent
                if parent != RESOURCE_ROOT and parent.is_dir():
                    try:
                        parent.rmdir()
                    except OSError:
                        pass

        new_mode = 'git-sparse' if (RESOURCE_ROOT / '.git').is_dir() else 'partial'
        self._write_state(
            local.get('source'),
            local.get('branch'),
            local.get('sha'),
            mode=new_mode,
            installed_modules=remaining,
        )
        with self.lock:
            self.remote = None
        return self.status(check=False)

    @staticmethod
    def _resource_path(name):
        """校验资源 ZIP 与 changes.json 使用的 POSIX 相对路径并返回路径对象。"""
        if not isinstance(name, str) or not name or '\x00' in name:
            raise ValueError(f'资源包含非法路径：{name}')
        parts = name.split('/')
        path = PurePosixPath(name)
        if (
            path.is_absolute()
            or '\\' in name
            or ':' in name
            or any(part in ('', '.', '..') for part in parts)
            or parts[0].lower() == '.git'
            or name == STATE_FILE
        ):
            raise ValueError(f'资源包含非法路径：{name}')
        return path

    @classmethod
    def _extract_resource_bundle(cls, archive, target):
        """校验 ZIP 条目与符号链接后解压到新建临时目录，空包和越界路径直接失败。"""
        target.mkdir()
        with zipfile.ZipFile(archive) as bundle:
            entries = bundle.infolist()
            if not entries:
                raise ValueError('下载的资源包为空。')
            for entry in entries:
                cls._resource_path(entry.filename.rstrip('/'))
                if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError(f'资源包包含符号链接：{entry.filename}')
            bundle.extractall(target)

    @staticmethod
    def _validate_resource_version(directory, version):
        """要求安装结果存在 version.json，且版本与本次 Mirror API 响应完全一致。"""
        version_file = directory / VERSION_FILE
        if not version_file.is_file():
            raise ValueError('下载的资源包缺少 version.json。')
        package_version = json.loads(version_file.read_text(encoding='utf-8')).get('version')
        if package_version != version:
            raise ValueError(f'资源包版本不一致：Mirror酱为 {version}，包内为 {package_version}。')

    @classmethod
    def _apply_incremental(cls, archive, temporary):
        """在旧资源副本上应用 changes.json，返回可原子替换的新目录。"""
        extracted = temporary / 'incremental'
        cls._extract_resource_bundle(archive, extracted)
        changes_file = extracted / 'changes.json'
        if not changes_file.is_file():
            raise ValueError('增量资源包缺少 changes.json。')
        changes = json.loads(changes_file.read_text(encoding='utf-8'))
        if not isinstance(changes, dict):
            raise ValueError('增量资源包 changes.json 格式无效。')
        keys = ('added', 'modified', 'deleted', 'added_dir', 'deleted_dir')
        for key in keys:
            values = changes.get(key, [])
            if not isinstance(values, list):
                raise ValueError(f'增量资源包 {key} 必须是数组。')
            paths = []
            for value in values:
                path = cls._resource_path(value)
                if path == PurePosixPath('changes.json'):
                    raise ValueError('增量资源包不能把 changes.json 作为安装文件。')
                paths.append(path)
            changes[key] = paths

        if not RESOURCE_ROOT.is_dir():
            raise ValueError('本地资源不存在，不能安装增量包。')
        updated = temporary / 'updated'
        shutil.copytree(RESOURCE_ROOT, updated, ignore=shutil.ignore_patterns('.git', STATE_FILE))
        for path in changes['deleted']:
            target = updated / path
            if target.is_dir() and not target.is_symlink():
                raise ValueError(f'增量删除项不是文件：{path}')
            target.unlink(missing_ok=True)
        for path in sorted(changes['deleted_dir'], key=lambda value: len(value.parts), reverse=True):
            target = updated / path
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
        for path in changes['added_dir']:
            (updated / path).mkdir(parents=True, exist_ok=True)
        for path in [*changes['added'], *changes['modified']]:
            source = extracted / path
            if not source.is_file():
                raise ValueError(f'增量资源包缺少文件：{path}')
            target = updated / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        return updated

    def _sync_with_mirror(self):
        """从 Mirror酱下载并安装本次响应指定的增量包或完整包。

        若本地副本之前是 Git 稀疏按需检出或已被部分卸载（非完整安装），禁止按 current_version
        请求增量包，强制下载完整包以补齐所有模块文件。
        """
        local = self.local()
        all_installed = len(local['installed_modules']) == len(RESOURCE_MODULES)
        is_complete = local['exists'] and all_installed and local.get('mode') not in ('git-sparse', 'partial')
        current_version = local.get('version') if is_complete else None
        if not isinstance(current_version, str):
            current_version = None
        data = self._mirror_latest(current_version)
        version = self._mirror_version(data)
        if current_version == version and not data.get('url'):
            data = self._mirror_latest()
            version = self._mirror_version(data)
        update_type = data.get('update_type')
        if data.get('url') and update_type not in ('full', 'incremental'):
            raise MirrorError('Mirror酱返回了不支持的资源包型。')
        package_kind = '增量' if update_type == 'incremental' else '完整'
        self._log(f'从 Mirror酱下载{package_kind}资源 {version}…')
        with tempfile.TemporaryDirectory(prefix='resources-', dir=RESOURCE_ROOT.parent) as temporary:
            temporary = Path(temporary)
            archive = temporary / 'resource.zip'
            download(data, archive, expected_type=update_type)
            if update_type == 'incremental':
                if not current_version:
                    raise ValueError('没有可应用的本地版本，不能安装增量包。')
                updated = self._apply_incremental(archive, temporary)
            else:
                updated = temporary / 'full'
                self._extract_resource_bundle(archive, updated)
            self._validate_resource_version(updated, version)
            staged = RESOURCE_ROOT.with_name(RESOURCE_ROOT.name + '.part')
            shutil.rmtree(staged, ignore_errors=True)
            shutil.move(str(updated), str(staged))
        self._replace_root(staged)

    def _sync_with_git(self, git, repository, branch, target_modules):
        """用 Git 按选中模块稀疏同步并返回同步后的提交号。

        新建副本优先使用 `--filter=blob:none --sparse --no-checkout`，真正只下载选中模块的对象；
        若远端镜像禁用 partial clone，则自动降级为 `--sparse --no-checkout`。
        """
        sparse_paths = [p for key in target_modules for p in RESOURCE_MODULE_MAP[key]['paths']]
        base = [git, *self.git_options()]
        root = str(RESOURCE_ROOT)
        module_desc = '、'.join(target_modules)
        if (RESOURCE_ROOT / '.git').is_dir():
            self._log(f'更新已有仓库（{branch} · 模块：{module_desc}）…')
            self._run([*base, '-C', root, 'remote', 'set-url', 'origin', repository], timeout=30)
            self._run([*base, '-C', root, 'sparse-checkout', 'init', '--cone'], timeout=60)
            self._run([*base, '-C', root, 'sparse-checkout', 'set', '--cone', *sparse_paths], timeout=120)
            self._run([*base, '-C', root, 'fetch', '--depth=1', 'origin', branch], timeout=1800)
            self._run([*base, '-C', root, 'reset', '--hard', 'FETCH_HEAD'], timeout=600)
            self._run([*base, '-C', root, 'clean', '-fdq', '-e', STATE_FILE], timeout=600)
        else:
            staged = RESOURCE_ROOT.with_name(RESOURCE_ROOT.name + '.part')
            shutil.rmtree(staged, ignore_errors=True)
            self._log(f'按需克隆 {repository}（{branch} · 模块：{module_desc}）…')
            try:
                self._run(
                    [
                        *base,
                        'clone',
                        '--depth=1',
                        '--filter=blob:none',
                        '--sparse',
                        '--no-checkout',
                        '--branch',
                        branch,
                        repository,
                        str(staged),
                    ],
                    timeout=3600,
                )
            except ValueError:
                shutil.rmtree(staged, ignore_errors=True)
                self._log('远端不支持部分克隆过滤，改用普通稀疏克隆…')
                self._run(
                    [
                        *base,
                        'clone',
                        '--depth=1',
                        '--sparse',
                        '--no-checkout',
                        '--branch',
                        branch,
                        repository,
                        str(staged),
                    ],
                    timeout=3600,
                )
            self._log(f'检出模块目录：{", ".join(sparse_paths)}…')
            self._run([*base, '-C', str(staged), 'sparse-checkout', 'set', '--cone', *sparse_paths], timeout=1800)
            self._run([*base, '-C', str(staged), 'checkout'], timeout=1800)
            self._replace_root(staged)
        return self._run([*base, '-C', root, 'rev-parse', 'HEAD'], timeout=30).strip()

    def _sync_with_zip(self, repository, branch):
        """没有 git 时下载 GitHub 分支完整压缩包替换本地副本；这条路径拿不到提交号，返回 None。"""
        owner, name = self._github_parts(repository)
        url = f'https://codeload.github.com/{owner}/{name}/zip/refs/heads/{branch}'
        self._log(f'没有可用的 git，下载完整压缩包 {url} …')
        with tempfile.TemporaryDirectory(prefix='resources-', dir=RESOURCE_ROOT.parent) as temporary:
            temporary = Path(temporary)
            archive = temporary / 'resource.zip'
            self._download(url, archive)
            with zipfile.ZipFile(archive) as bundle:
                names = bundle.namelist()
                if not names:
                    raise ValueError('下载的资源包为空。')
                for member in names:
                    if Path(member).is_absolute() or '..' in Path(member).parts:
                        raise ValueError(f'资源包含非法路径：{member}')
                bundle.extractall(temporary)
            extracted = temporary / names[0].split('/')[0]
            if not (extracted / VERSION_FILE).is_file():
                raise ValueError('下载的资源包缺少 version.json。')
            staged = RESOURCE_ROOT.with_name(RESOURCE_ROOT.name + '.part')
            shutil.rmtree(staged, ignore_errors=True)
            shutil.move(str(extracted), str(staged))
        self._replace_root(staged)
        return None

    def _download(self, url, target):
        """流式下载到文件，并按 20MB 的步长报告进度。"""
        opener = self._opener()
        with opener.open(url, timeout=120) as response, open(target, 'wb') as stream:
            total, reported = 0, 0
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                stream.write(chunk)
                total += len(chunk)
                if total - reported >= 20 << 20:
                    reported = total
                    self._log(f'已下载 {total / (1 << 20):.0f} MB…')
        self._log(f'下载完成，共 {total / (1 << 20):.1f} MB。')

    def _replace_root(self, staged):
        """先把旧目录挪开再换上新目录，失败时还原，避免出现半成品的资源目录。"""
        old = RESOURCE_ROOT.with_name(RESOURCE_ROOT.name + '.old')
        shutil.rmtree(old, ignore_errors=True)
        if RESOURCE_ROOT.exists():
            os.replace(RESOURCE_ROOT, old)
        try:
            os.replace(staged, RESOURCE_ROOT)
        except OSError:
            if old.exists() and not RESOURCE_ROOT.exists():
                os.replace(old, RESOURCE_ROOT)
            raise
        shutil.rmtree(old, ignore_errors=True)

    def _write_state(self, repository, branch, sha, mode=None, installed_modules=None):
        """把来源仓库、分支、提交、同步模式、已装模块与时间写进 .resource_state.json。"""
        version = None
        try:
            version = json.loads((RESOURCE_ROOT / VERSION_FILE).read_text(encoding='utf-8')).get('version')
        except (OSError, ValueError):
            pass
        state = dict(
            source=repository,
            branch=branch,
            sha=sha,
            version=version,
            mode=mode,
            installed_modules=installed_modules,
            synced_at=time.strftime('%Y-%m-%d %H:%M:%S'),
        )
        (RESOURCE_ROOT / STATE_FILE).write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )


resource_manager = ResourceManager()
