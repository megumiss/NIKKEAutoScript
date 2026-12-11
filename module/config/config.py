import copy
import operator
from datetime import datetime, timedelta
import threading
import time

from module.base.filter import Filter
from module.base.utils import ensure_time
from module.config.config_generated import GeneratedConfig
from module.config.event_stage import resolve_event_stage
from module.config.config_updater import ConfigUpdater
from module.config.delay import next_month_day, next_weekday
from module.config.manual_config import ManualConfig
from module.config.utils import deep_get, DEFAULT_TIME, deep_set, filepath_config, path_to_arg, dict_to_kv, \
    get_server_next_update, nearest_future
from module.config.watcher import ConfigWatcher
from module.exception import ScriptError, RequestHumanTakeover
from module.logger import logger


class TaskEnd(Exception):
    pass


class Function:
    def __init__(self, data):
        self.enable = deep_get(data, keys="Scheduler.Enable", default=False)
        self.command = deep_get(data, keys="Scheduler.Command", default="Unknown")
        self.next_run = deep_get(data, keys="Scheduler.NextRun", default=DEFAULT_TIME)

    def __str__(self):
        enable = "Enable" if self.enable else "Disable"
        return f"{self.command} ({enable}, {str(self.next_run)})"

    __repr__ = __str__

    def __eq__(self, other):
        if not isinstance(other, Function):
            return False

        if self.command == other.command and self.next_run == other.next_run:
            return True
        else:
            return False


def name_to_function(name):
    """
    Args:
        name (str):

    Returns:
        Function:
    """
    function = Function({})
    function.command = name
    function.enable = True
    return function


class NikkeConfig(ConfigUpdater, ManualConfig, GeneratedConfig, ConfigWatcher):
    stop_event: threading.Event = None
    bound = {}
    
    def __setattr__(self, key, value):
        if key in self.bound:
            path = self.bound[key]
            self.modified[path] = value
            if self.auto_update:
                self.update()
        else:
            super().__setattr__(key, value)

    def _resolve_config_placeholders(self, value):
        if isinstance(value, str) and '{config_name}' in value:
            return value.replace('{config_name}', str(self.config_name or 'nkas'))
        return value

    def __init__(self, config_name, task=None):
        # This will read ./config/<config_name>.json
        self.config_name = config_name
        # Raw json data in yaml file.
        self.data = {}
        # Modified arguments. Key: Argument path in yaml file. Value: Modified value.
        # All variable modifications will be record here and saved in method `save()`.
        self.modified = {}
        # Key: Argument name in GeneratedConfig. Value: Path in `data`.
        self.bound = {}
        # If write after every variable modification.
        self.auto_update = True
        # Force override variables
        # Key: Argument name in GeneratedConfig. Value: Modified value.
        self.overridden = {}
        # Scheduler queue, will be updated in `get_next_task()`, list of Function objects
        # pending_task: Run time has been reached, but haven't been run due to task scheduling.
        # waiting_task: Run time haven't been reached, wait needed.
        self.pending_task = []
        self.waiting_task = []
        # Task to run and bind.
        # Task means the name of the function to run in AzurLaneAutoScript class.
        self.task: Function
        # 当前任务由业务模块明确上报的实际结果，不随配置重载或任务排期改变。
        self.execution_result = None
        # Template config is used for dev tools
        self.is_template_config = config_name.startswith("template")

        if self.is_template_config:
            # For dev tools
            logger.info("Using template config, which is read only")
            self.auto_update = False
            self.task = name_to_function("template")
        else:
            self.load()

            if task is None:
                # Bind `Alas` by default which includes emulator settings.
                task = name_to_function("NKAS")
            else:
                # Bind a specific task for debug purpose.
                task = name_to_function(task)

            logger.info(f'task: {task.__str__()}')

            self.bind(task)
            self.task = task
            self.save()

        # logger.attr("Server", self.SERVER)
        logger.attr("Server", 'intl' if 'proximabeta' in self.Emulator_PackageName else 'tw')

    def init_task(self, task=None):
        if self.is_template_config:
            return

        self.load()
        if task is None:
            # Bind `Alas` by default which includes emulator settings.
            task = name_to_function("NKAS")
        else:
            # Bind a specific task for debug purpose.
            task = name_to_function(task)
        self.bind(task)
        self.task = task
        self.save()

    def load(self):
        self.data = self.read_file(self.config_name)
        self.config_override()
        for path, value in self.modified.items():
            deep_set(self.data, keys=path, value=value)

    def bind(self, func, func_set=None):
        """
        Args:
            func (str, Function): Function to run
            func_set (set): Set of tasks to be bound
        """
        if func_set is None:
            # 参数全局访问
            func_set = {"General", "NKAS", "Emulator", "PCClient"}

        if isinstance(func, Function):
            func = func.command

        func_set.add(func)

        logger.debug(f"Bind task {func_set}")

        # Bind arguments
        visited = set()
        self.bound.clear()
        for func in func_set:
            func_data = self.data.get(func, {})
            for group, group_data in func_data.items():
                for arg, value in group_data.items():
                    path = f"{group}.{arg}"
                    if path in visited:
                        continue
                    """
                        将 func_set 任务组 / 选项组 的 属性覆盖到 GeneratedConfig 的类变量
                    """
                    arg = path_to_arg(path)
                    value = self._resolve_config_placeholders(value)
                    super().__setattr__(arg, value)
                    self.bound[arg] = f"{func}.{path}"
                    visited.add(path)
        # Override arguments
        for arg, value in self.overridden.items():
            super().__setattr__(arg, value)

    def save(self, mod_name='nkas'):
        if not self.modified:
            return False
        for path, value in self.modified.items():
            deep_set(self.data, keys=path, value=value)
        logger.debug(
            f"Save config {filepath_config(self.config_name, mod_name)}, {dict_to_kv(self.modified)}"
        )
        # Don't use self.modified = {}, that will create a new object.
        self.modified.clear()
        self.write_file(self.config_name, data=self.data)
    def update(self):
        self.load()
        self.config_override()
        self.bind(self.task)
        self.save()
    def config_override(self):
        now = datetime.now().replace(microsecond=0)
        limited = set()
        def limit_next_run(tasks, limit):
            for task in tasks:
                if task in limited:
                    continue
                limited.add(task)
                next_run = deep_get(
                    self.data, keys=f"{task}.Scheduler.NextRun", default=None
                )
                if isinstance(next_run, datetime) and next_run > limit:
                    deep_set(self.data, keys=f"{task}.Scheduler.NextRun", value=now)
        # 当运行时间大于24小时之后时，设为现在运行
        limit_next_run(["Reward"], limit=now + timedelta(hours=24, seconds=-1))
        # limit_next_run(self.args.keys(), limit=now + timedelta(hours=24, seconds=-1))
        # 选择最新的活动
        # 仅在值真的变化时标记 modified：Web 端只读场景（如画面预览代理）也会
        # 实例化 NikkeConfig，无条件标记会导致每次实例化都重写配置文件，
        # 触发调度端 ConfigWatcher 反复重载。
        for task, event in zip(["Event", "Event2"], self.EVENTS):
            info = dict(deep_get(self.data, f'{task}.EventInfo', default={}))
            if info.get('Event') != event.get('event_id'):
                info['ManualStage'] = False
            stage = resolve_event_stage(event, manual=info)
            for key, value in {
                'Event': event.get('event_id'),
                'ManualStage': info.get('ManualStage', False),
                'StoryPart': stage.story_part,
                'StoryDifficulty': stage.story_difficulty,
            }.items():
                path = f"{task}.EventInfo.{key}"
                if deep_get(self.data, keys=path, default=None) != value:
                    self.modified[path] = value

    def get_next(self):
        """
        Returns:
            Function: Command to run
        """
        self.get_next_task()
        if self.pending_task:
            NikkeConfig.is_hoarding_task = False
            logger.info(f"Pending tasks: {[f.command for f in self.pending_task]}")
            task = self.pending_task[0]
            logger.attr("Task", task)
            return task
        else:
            NikkeConfig.is_hoarding_task = True
        if self.waiting_task:
            logger.info("No task pending")
            task = copy.deepcopy(self.waiting_task[0])
            """
                Alas：囤积任务，延迟X分钟执行
                task.next_run = (task.next_run + self.hoarding).replace(microsecond=0)
            """
            logger.attr("Task", task)
            return task
        else:
            logger.critical("No task waiting or pending")
            logger.critical("Please enable at least one task")
            raise RequestHumanTakeover

    def get_next_task(self):
        pending = []
        waiting = []
        error = []
        now = datetime.now()
        # func 为json中的任务属性
        """
        {
            'Scheduler': 
                {
                    'Enable': True, 
                    'NextRun': datetime.datetime(1989, 12, 27, 0, 0),
                    'Command': 'Restart',
                    'ServerUpdate': '04:00'
                 },
            'Storage': 
                {
                    'Storage': {}
                }
        } 
        
        Reward (Enable, 1989-12-27 00:00:00)
        """
        for func in self.data.values():
            func = Function(func)
            """
                跳过Scheduler.Enable为False的任务
            """
            if not func.enable:
                continue
            """
                从配置中获取的运行时间格式错误
            """
            if not isinstance(func.next_run, datetime):
                error.append(func)
            elif func.next_run < now:
                """
                    当前时间 > 该任务的下次运行时间
                """
                pending.append(func)
            else:
                waiting.append(func)
        """
            任务优先级
        """
        f = Filter(regex=r"(.*)", attr=["command"])
        f.load(self.SCHEDULER_PRIORITY)
        if pending:
            """
                待执行队列不进行排序，因为会影响到重启任务
            """
            pending = f.apply(pending)
        if waiting:
            """
                等待队列按运行时间排序显示
            """
            waiting = f.apply(waiting)
            waiting = sorted(waiting, key=operator.attrgetter("next_run"))
        if error:
            pending = error + pending
        self.pending_task = pending
        self.waiting_task = waiting
    def is_task_enabled(self, task):
        return bool(self.cross_get(keys=[task, 'Scheduler', 'Enable'], default=False))
    def cross_get(self, keys, default=None):
        """
        Get configs from other tasks.
        Args:
            keys (str, list[str]): Such as `{task}.Scheduler.Enable`
            default:
        Returns:
            Any:
        """
        return deep_get(self.data, keys=keys, default=default)

    def task_delay(self, server_update=None, target=None, minute=None, schedule=None, task=None):
        def ensure_delta(delay):
            return timedelta(seconds=int(ensure_time(delay, precision=3) * 60))
        run = []
        """
            服务器更新时
        """
        if server_update is not None:
            if server_update is True:
                server_update = self.Scheduler_ServerUpdate
            run.append(get_server_next_update(server_update))
        """
            按任务配置的周期（Scheduler.Cadence：每日/每周/每月）推迟到下一个时间点
        """
        if schedule is not None:
            cadence = self.Scheduler_Cadence
            if cadence == 'weekly':
                run.append(next_weekday(self.Scheduler_WeeklyDay, self.Scheduler_WeeklyTime))
            elif cadence == 'monthly':
                run.append(next_month_day(self.Scheduler_MonthlyDay, self.Scheduler_MonthlyTime))
            else:
                run.append(get_server_next_update(self.Scheduler_ServerUpdate))
        if target is not None:
            target = [target] if not isinstance(target, list) else target
            target = nearest_future(target)
            run.append(target)
        if minute is not None:
            run.append(datetime.now() + ensure_delta(minute))
        if len(run):
            run = min(run).replace(microsecond=0)
            kv = dict_to_kv(
                {
                    "server_update": server_update,
                    "schedule": schedule,
                    "target": target,
                    "minute": minute,
                },
                allow_none=False,
            )
            if task is None:
                task = self.task.command
            logger.info(f"Delay task `{task}` to {run} ({kv})")
            self.modified[f'{task}.Scheduler.NextRun'] = run
            self.update()
        else:
            raise ScriptError(
                "Missing argument in delay_next_run, should set at least one"
            )

    def task_call(self, task, force_call=True):
        if not deep_get(self.data, keys=f"{task}.Scheduler.NextRun", default=None):
            raise ScriptError(f"Task to call: `{task}` does not exist in user config")

        if force_call or self.is_task_enabled(task):
            logger.info(f"Task call: {task}")
            self.modified[f"{task}.Scheduler.NextRun"] = datetime.now().replace(
                microsecond=0
            )
            self.modified[f"{task}.Scheduler.Enable"] = True
            if self.auto_update:
                self.update()
            return True
        else:
            logger.info(f"Task call: {task} (skipped because disabled by user)")
            return False

    def task_result(self, status, reason=''):
        """上报当前任务的实际结果，供调度器写入执行历史。

        仅业务模块确认实际状态后调用；success 表示完成有效操作，skipped 表示因无任务
        内容、无剩余次数、已完成或功能未启用而跳过，failed 表示已捕获的业务失败。
        同一任务包含多个子项时，只要有一个有效完成就不应把整体上报为 skipped。
        """
        if status not in ('success', 'failed', 'skipped'):
            raise ValueError(f'Invalid task result: {status}')
        self.execution_result = {'status': status, 'reason': str(reason)[:200]}

    @staticmethod
    def task_stop(message=""):
        """
        Stop current task.

        Raises:
            TaskEnd:
        """
        if message:
            raise TaskEnd(message)
        else:
            raise TaskEnd

    def task_switched(self):
        """
        Check if needs to switch task.

        Raises:
            bool: If task switched
        """
        # Update event
        if self.stop_event is not None:
            if self.stop_event.is_set():
                return True
        prev = self.task
        self.load()
        new = self.get_next()
        if prev == new:
            logger.info(f"Continue task `{new}`")
            return False
        else:
            logger.info(f"Switch task `{prev}` to `{new}`")
            return True

    def override(self, **kwargs):
        """
        Override anything you want.
        Variables stall remain overridden even config is reloaded from yaml file.
        Note that this method is irreversible.
        """
        for arg, value in kwargs.items():
            self.overridden[arg] = value
            super().__setattr__(arg, value)

    def set_record(self, **kwargs):
        """
        Args:
            **kwargs: For example, `Emotion1_Value=150`
                will set `Emotion1_Value=150` and `Emotion1_Record=now()`
        """
        with self.multi_set():
            for arg, value in kwargs.items():
                record = arg.replace("Value", "Record")
                self.__setattr__(arg, value)
                self.__setattr__(record, datetime.now().replace(microsecond=0))

    def multi_set(self):
        """
        Set multiple arguments but save once.

        Examples:
            with self.config.multi_set():
                self.config.foo1 = 1
                self.config.foo2 = 2
        """
        return MultiSetWrapper(main=self)

    @property
    def EVENT_TYPE(self):
        return self.event_type

    @property
    def EVENT_MINI_GAME(self):
        return self.mini_game

    @property
    def EVENT_ID(self):
        return self.event_id

    @property
    def EVENT_COOP(self):
        return self.Coop_EventCoop

    @property
    def EVENT_EXTEND(self):
        return getattr(self, 'extend', False)
    
    @property
    def CLIENT_PLATFORM(self):
        return self.Client_Platform

class MultiSetWrapper:
    def __init__(self, main):
        """
        Args:
            main (NikkeConfig):
        """
        self.main = main
        self.in_wrapper = False

    def __enter__(self):
        if self.main.auto_update:
            self.main.auto_update = False
        else:
            self.in_wrapper = True
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self.in_wrapper:
            self.main.update()
            self.main.auto_update = True
