"""战斗接管的状态识别：准备弹窗、战斗中、胜负结算、剧情、附加继续页与野外地图。

战斗与准备弹窗模板均取自 1776×999 实机客户区截图。
附加页沿用半自动点击的继续提示资源，按横屏实测文字比例缩放，不将该提示作为胜利证据。
胜利模板仅保留完整的 STAGE CLEAR COUNT 字样，并提取亮色细笔画，避免结算角色背景影响匹配。
EX 关卡标题另取只含 "EX" 的窄模板：整条 "EX STAGE" 与普通关卡的 "38-20 STAGE" 共享 "STAGE"
字样，实测假命中 0.853，足以把普通关卡当成 EX 而跳过。

本模块只识别画面、不发输入：点什么、隔多久点由会话与执行层决定。
"""

from pathlib import Path

import cv2
import numpy as np

from module.campaign.vision.frame import CLIENT_SHAPE, minimap_closed, minimap_state
from module.simulation_room.assets import END_FIGHTING
from module.ui.assets import SKIP

ASSETS = Path(__file__).resolve().parent / 'assets'


def _load(name):
    """读取同目录 assets 下的模板；缺文件直接失败，避免运行时静默认不出状态。"""
    image = cv2.imread(str(ASSETS / name))
    if image is None:
        raise FileNotFoundError(ASSETS / name)
    return image


ENTER_BATTLE_TPL = _load('enter_battle_tpl.png')


AUTO_TPL = _load('battle_auto.png')
AUTO_SHOOT_TPL = _load('battle_auto_shoot.png')
PAUSE_TPL = _load('battle_pause.png')
VICTORY_TPL = _load('battle_victory.png')
DEFEAT_TPL = _load('battle_defeat.png')
ENTRY_CLOSE_TPL = _load('battle_entry_close.png')
EX_TITLE_TPL = _load('battle_ex_title.png')

# 状态模板的接受阈值（CCOEFF_NORMED）。实测每个模板在自身画面上为 1.000、在其余实机画面上最高 0.66，
# 所以 0.9 留了足够余量；进入战斗按钮因弹窗底色微变保留 0.8 判据。
THRESHOLD = .9
ENTRY_THRESHOLD = .8
EX_THRESHOLD = .85
# 半自动点击的 END_FIGHTING 是 720×1280 资源；1776×999 实机继续提示的文字尺寸为其 0.75 倍。
# 仅匹配底部提示区域，不把「可继续」作为胜利证据，也不放宽其它战斗状态的接受阈值。
CONTINUE_TEMPLATE_SCALE = .75
CONTINUE_THRESHOLD = .85
CONTINUE_ROI = (740, 810, 1040, 930)
# 通用 SKIP 资源按横屏实测比例缩放；只搜索右上角，避免将正文或其它菜单文字作为跳过按钮。
STORY_SKIP_TEMPLATE_SCALE = .78
STORY_SKIP_THRESHOLD = .85
STORY_SKIP_ROI = (1580, 0, 1776, 100)
# 橙色判据统一用同一段 HSV：准备弹窗的快速战斗按钮与战斗中的 AUTO 亮笔画都是「橙色 = 可用／已开」。
ORANGE_LOW, ORANGE_HIGH = (5, 110, 110), (30, 255, 255)
QUICK_BATTLE_ROI = (900, 830, 1130, 856)
QUICK_BATTLE_ORANGE_RATIO = .2
# 复用半自动战斗的灰色关闭图标思路，但按 1776×999 客户区重裁准星与 AUTO 字样。
# 灰度形状用于定位，原模板亮笔画上的灰色／橙色用于区分关闭／开启，避免量整框的沙漠背景。
AUTO_PRESENT_SCORE = .9
AUTO_ORANGE_RATIO = .5
AUTO_NEUTRAL_RATIO = .9
AUTO_HUD_ROI = (0, 0, 360, 180)
AUTO_CONTROLS = ('shoot', 'burst')
# 爆裂阶段六边形固定 ROI；彩色像素用于确认阶段存在，橙红色 III 阶段没有后续角色卡可点。
BURST_STAGE_ROI = (1604, 386, 1648, 420)
BURST_STAGE_MIN_COLOR_RATIO = .03
BURST_STAGE_III_HUE_MAX = 18
# 爆裂角色卡固定 ROI 与点击中心；底边和右边用于确认黑色矩形边框，卡内中央纯白倒计时数字用于排除冷却中角色。
BURST_CARD_BORDER_DARK_RATIO = .65
BURST_CD_CENTER_Y = (22, 68)
BURST_CD_CENTER_X = (18, 84)
BURST_CD_WHITE_MIN = 220
BURST_CD_DIGIT_HEIGHT = (22, 30)
BURST_CD_DIGIT_WIDTH = (6, 20)
BURST_CD_DIGIT_MIN_AREA = 100
BURST_CARD_SLOTS = (
    ((1646, 427, 1747, 517), (1696., 472.)),
    ((1646, 518, 1747, 608), (1696., 564.)),
    ((1646, 609, 1747, 700), (1696., 655.)),
)


# 四个固定位置模板的裁剪搜索 ROI（1776×999 客户区像素，四周保留充足边距防 UI 微漂移）
PAUSE_ROI = (1680, 0, 1776, 100)
VICTORY_ROI = (760, 500, 1220, 680)
DEFEAT_ROI = (520, 120, 1256, 660)
ENTRY_ROI = (840, 840, 1240, 999)
_VICTORY_KERNEL = np.ones((5, 5), np.uint8)
_VICTORY_TOPHAT_TPL = cv2.morphologyEx(
    cv2.cvtColor(VICTORY_TPL, cv2.COLOR_BGR2GRAY),
    cv2.MORPH_TOPHAT,
    _VICTORY_KERNEL,
)


def orange_ratio(image, roi):
    """一块 ROI 里橙色像素的占比；两处「橙色判可用」共用同一段 HSV。"""
    x1, y1, x2, y2 = roi
    hsv = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    return float(cv2.inRange(hsv, ORANGE_LOW, ORANGE_HIGH).mean()) / 255


def score(template, image, roi=None):
    """模板在指定 ROI（缺省整幅客户区）里的最高归一化相关分数；模板比区域大时返回 0。"""
    region = image
    if roi is not None:
        x1, y1, x2, y2 = roi
        region = image[y1:y2, x1:x2]
    if template.shape[0] > region.shape[0] or template.shape[1] > region.shape[1]:
        return 0.
    return float(cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))[1])


def victory_score(image):
    """匹配胜利结算的完整标题笔画，抑制随角色变化的背景颜色与明暗。

    输入为 1776×999 BGR 客户区。仅在胜利标题所在 ROI 内转灰度并做 5×5 白顶帽，
    与预计算的模板顶帽图匹配，不依赖角色立绘、关卡编号或通关次数；匹配仍须达到统一的 0.9 阈值。
    """
    x1, y1, x2, y2 = VICTORY_ROI
    foreground = cv2.morphologyEx(
        cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY),
        cv2.MORPH_TOPHAT,
        _VICTORY_KERNEL,
    )
    return score(_VICTORY_TOPHAT_TPL, foreground)


_SCALED_GRAY_CACHE = {}


def _scaled_asset_gray(asset, scale):
    """缓存项目通用模板按横屏比例缩放后的灰度图，避免每帧重复转灰度与插值缩放。"""
    asset.ensure_template()
    key = (id(asset), id(asset.image), scale)
    cached = _SCALED_GRAY_CACHE.get(key)
    if cached is not None:
        return cached
    tpl = cv2.resize(
        cv2.cvtColor(asset.image, cv2.COLOR_RGB2GRAY),
        None,
        fx=scale,
        fy=scale,
        interpolation=cv2.INTER_AREA,
    )
    _SCALED_GRAY_CACHE[key] = tpl
    return tpl


def continue_prompt(image):
    """复用半自动点击的继续文字模板，返回提示匹配度及客户区点击中心。

    输入为 1776×999 BGR 客户区；资源由 END_FIGHTING 按当前语言提供，以 0.75 倍缩放
    适配横屏文字尺寸。只在底部中央匹配，灰度相关允许升级遮罩使提示变暗。
    分数不足 CONTINUE_THRESHOLD 时位置返回 None；提示不证明胜利，不能据此清除敌人。
    """
    template = _scaled_asset_gray(END_FIGHTING, CONTINUE_TEMPLATE_SCALE)
    x1, y1, x2, y2 = CONTINUE_ROI
    region = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
        return 0., None
    _, best, _, point = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
    if best < CONTINUE_THRESHOLD:
        return float(best), None
    height, width = template.shape
    return float(best), [x1 + point[0] + width / 2, y1 + point[1] + height / 2]


def story_skip(image):
    """定位剧情右上角的 SKIP 按钮，返回匹配度及客户区点击中心。

    输入为 1776×999 BGR 客户区；复用通用 SKIP 资源，以实测的 0.78 倍适配横屏文字。
    只在右上角匹配，分数不足 STORY_SKIP_THRESHOLD 时位置返回 None，不提供固定坐标兜底。
    按钮可能出现在战前或战后；其出现、消失均不能作为胜利证据。
    """
    template = _scaled_asset_gray(SKIP, STORY_SKIP_TEMPLATE_SCALE)
    x1, y1, x2, y2 = STORY_SKIP_ROI
    region = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
        return 0., None
    _, best, _, point = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
    if best < STORY_SKIP_THRESHOLD:
        return float(best), None
    height, width = template.shape
    return float(best), [x1 + point[0] + width / 2, y1 + point[1] + height / 2]


def quick_battle_available(image):
    """准备弹窗里的快速战斗按钮是否可用（橙色实心）。只在该弹窗可见时才有意义。"""
    return orange_ratio(image, QUICK_BATTLE_ROI) > QUICK_BATTLE_ORANGE_RATIO


def auto_control(image, template):
    """定位一个自动战斗按钮并区分开启、关闭和未知，不为未定位或中间颜色提供点击许可。

    只搜索客户区左上战斗 HUD，灰度形状匹配须达 0.9。颜色只取模板灰色图标的亮笔画：
    至少 50% 橙色为开启，至少 90% 低饱和亮笔画为关闭，其余为未知；模板外背景不参与。
    返回的 point 为当次检测框中心，按钮随 HUD 小幅移动时不使用旧固定坐标。
    """
    left, top, right, bottom = AUTO_HUD_ROI
    region = image[top:bottom, left:right]
    gray = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
    _, best, _, location = cv2.minMaxLoc(cv2.matchTemplate(
        cv2.cvtColor(region, cv2.COLOR_BGR2GRAY), gray, cv2.TM_CCOEFF_NORMED))
    x, y = location
    height, width = gray.shape
    box = [left + x, top + y, left + x + width, top + y + height]
    result = dict(status='unknown', score=float(best), box=box, point=None, orange_ratio=None)
    if best < AUTO_PRESENT_SCORE:
        return result
    glyph = gray > 90
    hsv = cv2.cvtColor(region[y:y + height, x:x + width], cv2.COLOR_BGR2HSV)
    orange = cv2.inRange(hsv, ORANGE_LOW, ORANGE_HIGH) > 0
    ratio = float(orange[glyph].mean())
    neutral = float(((hsv[:, :, 1] < 90) & (hsv[:, :, 2] > 70))[glyph].mean())
    result.update(orange_ratio=ratio, neutral_ratio=neutral)
    if ratio >= AUTO_ORANGE_RATIO:
        result['status'] = 'on'
    elif neutral >= AUTO_NEUTRAL_RATIO:
        result['status'] = 'off'
    if result['status'] != 'unknown':
        result['point'] = [box[0] + width / 2, box[1] + height / 2]
    return result


def auto_controls(image):
    """分别读取自动射击准星和自动爆发 AUTO，不把两个独立开关当成同一个按钮。"""
    return dict(shoot=auto_control(image, AUTO_SHOOT_TPL), burst=auto_control(image, AUTO_TPL))


def _burst_card_on_cooldown(roi):
    """判断单个爆裂角色卡 ROI 是否处于冷却倒计时状态。

    冷却中的角色卡会在卡片中央渲染纯白数字倒计时（约 26px 高，不贴近上下边缘）；
    检测到此类独立纯白数字连通域即视为冷却未就绪，避免重复点击无法释放的卡槽。
    """
    y1, y2 = BURST_CD_CENTER_Y
    x1, x2 = BURST_CD_CENTER_X
    center = roi[y1:y2, x1:x2]
    white = (
        (center[:, :, 0] >= BURST_CD_WHITE_MIN)
        & (center[:, :, 1] >= BURST_CD_WHITE_MIN)
        & (center[:, :, 2] >= BURST_CD_WHITE_MIN)
    ).astype(np.uint8)
    count, _, stats, _ = cv2.connectedComponentsWithStats(white)
    height_limit = center.shape[0] - 3
    for index in range(1, count):
        _, y, width, height, area = (int(value) for value in stats[index])
        if area < BURST_CD_DIGIT_MIN_AREA:
            continue
        if not (BURST_CD_DIGIT_HEIGHT[0] <= height <= BURST_CD_DIGIT_HEIGHT[1]):
            continue
        if not (BURST_CD_DIGIT_WIDTH[0] <= width <= BURST_CD_DIGIT_WIDTH[1]):
            continue
        if y < 3 or (y + height) > height_limit:
            continue
        return True
    return False


def ready_burst_points(image):
    """直接检查三个角色卡 ROI，按从上到下顺序返回可用爆裂角色中心。

    输入必须为 1776×999 BGR 客户区。先通过阶段六边形的彩色像素确认当前处于爆裂阶段，
    橙红色 III 阶段没有后续爆裂可点，直接返回空列表；I/II 阶段再要求角色卡底边和右边
    至少 65% 为灰度低于 70 的暗像素，且卡片中央未出现冷却倒计时数字。
    """
    if image is None or image.shape != CLIENT_SHAPE:
        return []
    x1, y1, x2, y2 = BURST_STAGE_ROI
    stage_hsv = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    colored = (stage_hsv[:, :, 1] > 40) & (stage_hsv[:, :, 2] >= 180)
    if float(colored.mean()) < BURST_STAGE_MIN_COLOR_RATIO:
        return []
    if float(np.median(stage_hsv[:, :, 0][colored])) <= BURST_STAGE_III_HUE_MAX:
        return []
    points = []
    for (x1, y1, x2, y2), point in BURST_CARD_SLOTS:
        roi = image[y1:y2, x1:x2]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        bottom = gray[-5:, 5:-5]
        right = gray[5:-5, -5:]
        if float((bottom < 70).mean()) < BURST_CARD_BORDER_DARK_RATIO:
            continue
        if float((right < 70).mean()) < BURST_CARD_BORDER_DARK_RATIO:
            continue
        if _burst_card_on_cooldown(roi):
            continue
        points.append(point)
    return points


def ex_stage(image):
    """准备弹窗是不是 EX 关卡：标题区只含 EX 两个字母的窄模板达标即算。"""
    return score(EX_TITLE_TPL, image) >= EX_THRESHOLD


def field_visible(image):
    """画面是否回到野外地图：紧凑小地图可见，或处于手动关闭后的左上角控件态。

    战斗、结算与准备弹窗都没有小地图面板与左上控件，统一复用 frame.py 的同源判据。
    """
    return minimap_state(image) == 'compact' or minimap_closed(image)


def classify(scores, field, quick):
    """把一路打分与野外判据判成一个状态；纯函数，便于用假分数固定优先级。

    scores 的键是 auto_tpl / pause / victory / defeat / entry / story_skip / continue。
    优先级依次为战败、胜利、准备弹窗、剧情、战斗中、附加继续页，最后才是野外——野外判据
    只看小地图，放最后可以避免弹窗盖住画面时被误判成回到野外。quick 是快速战斗橙色判据的结果，
    只在对应状态里有意义。剧情跳过优先于战斗 HUD，避免对剧情背后的战斗界面发送输入。
    底部继续提示只在其它战斗状态未命中时接管；跳过与继续均不能作为胜利证据。
    """
    if scores.get('defeat', 0.) >= THRESHOLD:
        return {'state': 'defeat', 'quick': quick}
    if scores.get('victory', 0.) >= THRESHOLD:
        return {'state': 'victory', 'quick': quick}
    if scores.get('entry', 0.) >= ENTRY_THRESHOLD:
        return {'state': 'entry', 'quick': quick}
    if scores.get('story_skip', 0.) >= STORY_SKIP_THRESHOLD:
        return {'state': 'story', 'quick': quick}
    if max(scores.get('auto_tpl', 0.), scores.get('pause', 0.)) >= THRESHOLD:
        return {'state': 'battle', 'quick': quick}
    if scores.get('continue', 0.) >= CONTINUE_THRESHOLD:
        return {'state': 'continue', 'quick': quick}
    if field:
        return {'state': 'field', 'quick': quick}
    return {'state': 'unknown', 'quick': quick}


def battle_state(image):
    """识别一帧 1776×999 客户区截图属于战斗接管的哪个状态。

    返回 dict(state, quick, scores, quick_ratio, auto_controls, continue_point, skip_point)：
    state 为 defeat / victory / entry / story / battle / continue / field / unknown，
    quick 只在 entry 时有意义；continue_point 与 skip_point 仅在各自通过门限时可用。
    auto_controls 分别提供自动射击与自动爆发两个按钮的状态、分数与落点。
    """
    if image is None or image.shape != CLIENT_SHAPE:
        raise ValueError('战斗状态识别需要 1776×999 的三通道客户区截图。')
    controls = auto_controls(image)
    continue_score, continue_point = continue_prompt(image)
    skip_score, skip_point = story_skip(image)
    scores = {'auto_tpl': max(item['score'] for item in controls.values()), 'pause': score(PAUSE_TPL, image, PAUSE_ROI),
              'victory': victory_score(image), 'defeat': score(DEFEAT_TPL, image, DEFEAT_ROI),
              'entry': score(ENTER_BATTLE_TPL, image, ENTRY_ROI), 'continue': continue_score, 'story_skip': skip_score}
    quick_ratio = orange_ratio(image, QUICK_BATTLE_ROI)
    quick = bool(scores['entry'] >= ENTRY_THRESHOLD and quick_ratio > QUICK_BATTLE_ORANGE_RATIO)
    return dict(classify(scores, field_visible(image), quick), scores=scores,
                quick_ratio=quick_ratio, auto_controls=controls,
                continue_point=continue_point, skip_point=skip_point)


def value_text(value):
    """把一项识别数值（模板分或橙色占比）写成日志文本；缺项显示为「—」，免得被读成 0.000 的假分数。"""
    return '—' if value is None else f'{float(value):.3f}'


def score_text(scores, key):
    """把一项模板分写成日志文本；缺项显示为「—」，免得替身或旧快照被读成假分数。"""
    return value_text((scores or {}).get(key))
