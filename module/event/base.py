import importlib
from functools import cached_property

from module.base.timer import Timer
from module.config.event_stage import resolve_event_stage
from module.event.assets import *
from module.logger import logger
from module.ui.assets import GOTO_BACK
from module.ui.ui import UI


class EventSelectError(Exception):
    pass


class EventUnavailableError(Exception):
    pass


class ChallengeNotFoundError(Exception):
    pass


DEFAULT_EVENT_TASK_ORDER = (
    'login_stamp',
    'challenge',
    'hard_ticket',
    'story',
    'game',
    'reward',
    'event_extend',
    'shop',
)


class EventInfo:
    def __init__(self, id, name, type, mini_game, mini_game_play, extend, story_part, story_difficulty,
                 pending_click_offset=(0, 0), pending_finder=None, task_order=None, story_2_normal_sweep_scroll=False):
        self.id: str = id
        self.name: str = name
        self.type: int = type
        self.mini_game: bool = mini_game
        self.mini_game_play: bool = mini_game_play
        self.extend: bool = extend
        self.story_part: str = story_part
        self.story_difficulty: str = story_difficulty
        self.pending_click_offset = pending_click_offset
        self.pending_finder = pending_finder
        self.story_2_normal_sweep_scroll: bool = story_2_normal_sweep_scroll
        self.task_order = list(task_order) if task_order is not None else list(DEFAULT_EVENT_TASK_ORDER)


STORY_PART_ASSET_PREFIX = {'Story_1': 'STORY1', 'Story_2': 'STORY2'}


class EventAssetsProxy:
    """
    按当前剧情章节把业务代码请求的原模板名解析到 STORY1/STORY2 前缀变体常量。

    类型 3 在 story 切换前后同名模板（如 EVENT_CHECK）对应两套界面布局，导出时以
    `<前缀>__<原名>` 形式并存（如 STORY1__EVENT_CHECK、STORY2__EVENT_CHECK）。
    优先返回当前 story_part 对应前缀的常量，缺失时回退到不带前缀的原名常量（兼容共享模板、
    底包复制模板和未使用前缀导出的历史活动）；两者都不存在时抛 AttributeError。
    """

    def __init__(self, module, story_part):
        """绑定底层 assets 模块与当前章节（Story_1 / Story_2）；章节决定前缀映射。"""
        self._module = module
        self._story_part = story_part

    def __getattr__(self, name):
        """先查 `<当前前缀>__<name>` 再回退 `<name>`；下划线内部属性直接透传底层模块。"""
        if name.startswith('_'):
            return getattr(self._module, name)
        prefix = STORY_PART_ASSET_PREFIX.get(self._story_part)
        if prefix:
            variant = getattr(self._module, f'{prefix}__{name}', None)
            if variant is not None:
                return variant
        return getattr(self._module, name)

    def __dir__(self):
        """返回底层模块常量列表，保证按前缀扫描 *_STAGE_PENDING 的代码正常工作。"""
        return dir(self._module)


class EventBase(UI):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.event_assets = EventAssetsProxy(self.load_event_assets('assets'), self.event.story_part)
        if self.event.mini_game:
            self.minigame_assets = self.load_event_assets('assets_game')

    def load_event_assets(self, module_name):
        """动态加载资源模块"""
        event_id = self.event.id
        try:
            module_name = f'module.event.{event_id}.{module_name}'
            return importlib.import_module(module_name)
        except ImportError:
            logger.warning(f'Assets module not found: {module_name}')
            raise EventUnavailableError

    @cached_property
    def event(self) -> EventInfo:
        target_event_id = getattr(self.config, 'EventInfo_Event', None)

        event_config = next(
            (e for e in self.config.EVENTS if e.get('event_id') == target_event_id), self.config.EVENTS[0]
        )
        stage = resolve_event_stage(event_config, manual={
            'Event': target_event_id,
            'ManualStage': getattr(self.config, 'EventInfo_ManualStage', False),
            'StoryPart': getattr(self.config, 'EventInfo_StoryPart', None),
            'StoryDifficulty': getattr(self.config, 'EventInfo_StoryDifficulty', None),
        })
        event_config = dict(event_config, story_part=stage.story_part, story_difficulty=stage.story_difficulty)
        event_config.setdefault('pending_click_offset', (0, 0))

        for k, v in event_config.items():
            self.config.__setattr__(k, v)

        return EventInfo(
            id=event_config.get('event_id'),
            name=event_config.get('event_name'),
            type=event_config.get('event_type'),
            mini_game=event_config.get('mini_game'),
            mini_game_play=event_config.get('mini_game_play'),
            extend=event_config.get('extend'),
            story_part=event_config.get('story_part'),
            story_difficulty=event_config.get('story_difficulty'),
            pending_click_offset=event_config.get('pending_click_offset', (0, 0)),
            pending_finder=event_config.get('pending_finder'),
            task_order=event_config.get('task_order'),
            story_2_normal_sweep_scroll=event_config.get('story_2_normal_sweep_scroll', False),
        )

    def pending_finder_for(self, story):
        """
        按章节和难度获取 pending_finder，story 形如 story_1_normal / story_2_hard。
        兼容旧格式：配置本身带 mode 字段时，对所有章节/难度生效。
        """
        finder = self.event.pending_finder
        if not finder:
            return None
        if finder.get('mode') == 'grid':
            return finder
        return finder.get(story)

    def back_to_event(self):
        logger.info('Back to event')
        click_timer = Timer(0.3)
        event_timer = Timer(3, count=5)

        # 回到活动主页
        while 1:
            self.device.screenshot()

            if self.appear(self.event_assets.EVENT_CHECK, offset=(30, 30)):
                if not event_timer.started():
                    event_timer.start()
                if event_timer.reached():
                    break
            else:
                event_timer.clear()

            if (
                click_timer.reached()
                and not self.appear(self.event_assets.EVENT_CHECK, offset=(30, 30))
                and self.appear_then_click_any([self.event_assets.GOTO_BACK, GOTO_BACK], offset=10, interval=2)
            ):
                click_timer.reset()
                continue
