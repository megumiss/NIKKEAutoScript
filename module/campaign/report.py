"""自动推图日志词表与坐标格式化工具。"""

import numpy as np

GOAL_REASONS = {
    'reachable_main_enemy': '可达存活主线/普通敌人中路径最优',
    'reachable_boss': '所有普通敌人已清，前往关底 Boss',
    'unlock_blocked_facility': '踩下绑定机关解除挡路设施',
    'route_scheduled_trigger': '按静态推算路线先踩解封机关，避免绕回头路',
    'route_unlock_blocked_zone': '按静态推算路线踩机关解封后续主线分区',
    'scout_unobserved_stage': '展开小地图定点核验未观测战斗关卡',
    'scout_recheck_spawned_stage': '复核疑似延迟/返程刷出的后续关卡',
    'advance_toward_unobserved_stage': '沿路网向未观测关卡方向推进',
    'nearest_collectible': '可达收集品中路径最短',
    'collectible_after_flip_portal': '本区收集品已清，跨翻转电梯前往下一分区',
    'collectible_clear_blocking_enemy': '清理紧邻收集品的普通敌人',
    'no_remaining_targets': '本章已无可处理战斗目标',
    'all_collectibles_processed': '本章收集品已全部处理完毕',
    'collectibles_chapter_full': '本章收集品进度已满，提前结束',
    'collectibles_unreachable': '剩余收集品被阻断或不可达',
    'squad_off_mesh': '小队起点偏离导航网格，触发大地图重定位',
}

LOCALIZATION = {
    'accepted': '已确认',
    'needs_review': '待复核',
    'rejected': '未通过',
}

MINIMAP_MODES = {'compact': '紧凑', 'expanded': '展开'}

BATTLE_STATES = {
    'entry': '战斗准备弹窗',
    'battle': '战斗中',
    'victory': '胜利结算',
    'defeat': '战败结算',
    'continue': '继续提示',
    'story': '剧情页面',
    'field': '野外画面',
    'unknown': '未识别',
}


def label(table, value):
    """按词表翻译内部状态码，未命中时原样返回。"""
    return table.get(value, value)


def points_text(value):
    """把 2D/3D 点或点列格式化为一位小数文本。"""
    points = np.asarray(value, float)
    if points.ndim == 1:
        return '(' + ', '.join(f'{number:.1f}' for number in points) + ')'
    return '[' + ', '.join('(' + ', '.join(f'{number:.1f}' for number in point) + ')' for point in points) + ']'
