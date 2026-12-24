"""小队离屏标记：白色圆环加一个朝外的小三角，出现即说明小队不在画面内，点圆心可把小队移回中央。

不走 YOLO。环半径与三角形状固定，环内头像会变，所以只验证几何，不比对内容。
亮背景连入环外一圈时，先分离延伸到头像外的白色背景，再验证三角窄尖和两侧暗隙。
不确定时仍返回空，避免把圆形场景物当作可点击头像。
"""

import cv2
import numpy as np

CLIENT_SIZE = (1776, 999)
# 1776×999 客户区上环半径实测 32～33 像素；环带与环外一圈按此设定。
RADIUS = 32.5
RING_BAND = 3
OUTER_BAND = (5, 11)
SECTORS = 36
RING_COVERAGE = .95
# 环带白占比：细环实测 0.34～0.40，粗白边的圆形物 0.47 以上，实心白盘为 1；候选排序也按接近典型值。
RING_FILL = (.28, .45)
FILL_TYPICAL = .37
# 环外一圈只允许尾巴这一小段连续高亮。
OUTER_COVERAGE = .45
TAIL_RUN = (2, 8)
# 尾巴必须朝画面外侧：在圆心所在象限上，任一轴不得明显指回画面中心，且至少一轴明显指向外侧。
OUTWARD_BACK = -.5
OUTWARD_MIN = .7
# 候选圆心在半分辨率上找：环带响应减去环外一圈响应，细环约 0.2，实心或纹理亮区接近 0；
# 只按响应排序会让淡色地面上成百上千的亮斑把细环挤出名单。
SCALE = 2
RESPONSE = (.15, .75)
INNER_MAX = .9
CONTRAST = .10
PEAKS = 64

REACH = int(np.ceil(RADIUS + OUTER_BAND[1])) + 1
_yy, _xx = np.mgrid[-REACH:REACH + 1, -REACH:REACH + 1]
_distance = np.hypot(_xx, _yy)
SECTOR = (np.degrees(np.arctan2(_yy, _xx)) % 360 * SECTORS / 360).astype(int) % SECTORS
RING = (_distance >= RADIUS - RING_BAND) & (_distance <= RADIUS + RING_BAND)
OUTER = (_distance >= RADIUS + OUTER_BAND[0]) & (_distance <= RADIUS + OUTER_BAND[1])
# 原生三角尖到圆心约 50px。取样延伸到 56px，区分有限的三角和延伸出取样区的背景亮边。
BACKGROUND_REACH = 56
_by, _bx = np.mgrid[-BACKGROUND_REACH:BACKGROUND_REACH + 1, -BACKGROUND_REACH:BACKGROUND_REACH + 1]
_br = np.hypot(_bx, _by)
BACKGROUND_ANNULUS = (_br >= RADIUS + RING_BAND) & (_br <= BACKGROUND_REACH)
BACKGROUND_EDGE = BACKGROUND_ANNULUS & (_br >= BACKGROUND_REACH - np.sqrt(2))
BACKGROUND_OUTER = (_br >= RADIUS + OUTER_BAND[0]) & (_br <= RADIUS + OUTER_BAND[1])
BACKGROUND_SECTOR = (np.degrees(np.arctan2(_by, _bx)) % 360 * SECTORS / 360).astype(int) % SECTORS
PORTRAIT_REACH = 23
_py, _px = np.mgrid[-PORTRAIT_REACH:PORTRAIT_REACH + 1, -PORTRAIT_REACH:PORTRAIT_REACH + 1]
PORTRAIT_INTERIOR = _px ** 2 + _py ** 2 <= (PORTRAIT_REACH - 1) ** 2
# 内圈缺少纹理时，绕整圈以 2.5° 采样验证细白线及其外侧暗隙。
_ring_angles = np.linspace(0., 2. * np.pi, 4 * SECTORS, endpoint=False)[:, None]
_ring_radii = np.r_[np.arange(31.5, 34., .5), np.arange(35.5, 39., .5)]
_ring_x = np.rint(np.cos(_ring_angles) * _ring_radii).astype(np.intp)
_ring_y = np.rint(np.sin(_ring_angles) * _ring_radii).astype(np.intp)
# 在沿尾尖朝向的坐标中取样。亮芯逐行缩窄，尾巴和圆环之间以及亮芯两侧应留暗隙。
TIP_REACH = 52
_tip_r, _tip_t = np.mgrid[35:49, -10:11]
TIP_CORE = (_tip_r >= 42) & (np.abs(_tip_t) <= np.maximum(1., 4.5 - (_tip_r - 42) * .7))
TIP_GAP = (_tip_r <= 38) & (np.abs(_tip_t) <= 5)
TIP_SIDES = (_tip_r >= 44) & (np.abs(_tip_t) >= 6)


def annulus(radius, band):
    """归一化的圆环卷积核，用于在半分辨率上一次算出环带亮度占比。

    核做了归一化，卷积结果直接就是环带内亮像素的比例，RESPONSE、CONTRAST 这些阈值才能按
    比例写成固定值；传入的半径和环宽都应先除以 SCALE。
    """
    reach = int(np.ceil(radius + band))
    yy, xx = np.mgrid[-reach:reach + 1, -reach:reach + 1]
    distance = np.hypot(xx, yy)
    kernel = ((distance >= radius - band) & (distance <= radius + band)).astype(np.float32)
    return kernel / kernel.sum()


def disc(radius):
    """归一化的实心圆卷积核，用来量环内亮度。

    与 annulus 同样做归一化，响应即圆内亮像素比例；环内是会变的头像，占比接近 1 说明是
    实心白盘之类的场景物，可以据此（INNER_MAX）排掉。
    """
    reach = int(np.ceil(radius))
    yy, xx = np.mgrid[-reach:reach + 1, -reach:reach + 1]
    kernel = (np.hypot(xx, yy) <= radius).astype(np.float32)
    return kernel / kernel.sum()


KERNEL = annulus(RADIUS / SCALE, RING_BAND / SCALE)
INNER = disc((RADIUS - RING_BAND - 2) / SCALE)
OUTER_KERNEL = annulus((RADIUS + sum(OUTER_BAND) / 2) / SCALE, (OUTER_BAND[1] - OUTER_BAND[0]) / 2 / SCALE)


def bright(image, minimum=200):
    """按亮度下限提取低饱和白像素；更高下限仅用于环外亮背景的连通分析。"""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    return (hsv[:, :, 2] > minimum) & (hsv[:, :, 1] < 60)


def longest_run(flags):
    """环形扇区里最长的一段连续命中，返回长度与起始扇区。"""
    length = len(flags)
    best, best_start, current = 0, None, 0
    for index, value in enumerate(np.concatenate([flags, flags])):
        if not value:
            current = 0
            continue
        current += 1
        if current > best:
            best, best_start = current, index - current + 1
    if best_start is None:
        return 0, None
    return min(best, length), best_start % length


def measure(mask, cx, cy):
    """以整数圆心统计环带与环外一圈的亮像素；贴近画面边缘无法取样时返回 None。"""
    cx, cy = int(round(cx)), int(round(cy))
    if cx - REACH < 0 or cy - REACH < 0 or cx + REACH >= mask.shape[1] or cy + REACH >= mask.shape[0]:
        return None
    patch = mask[cy - REACH:cy + REACH + 1, cx - REACH:cx + REACH + 1]
    ring_hit = np.zeros(SECTORS, bool)
    ring_hit[SECTOR[RING & patch]] = True
    outer_hit = np.zeros(SECTORS, bool)
    outer_hit[SECTOR[OUTER & patch]] = True
    run, start = longest_run(outer_hit)
    return dict(fill=float(patch[RING].mean()), coverage=float(ring_hit.mean()),
                outer_coverage=float(outer_hit.mean()), tail_run=run, tail_start=start)


def tail_verified(score):
    """环外一圈的高亮是否符合「只有一条朝外小三角」的形态。

    真标记在环外只多出尾巴这一小段连续扇区，所以整圈亮度占比要低，且最长连续段落在
    TAIL_RUN 之内：太短是噪声毛刺，太长则是粗白边或亮背景，都不能当成尾巴。
    """
    return score['outer_coverage'] <= OUTER_COVERAGE and TAIL_RUN[0] <= score['tail_run'] <= TAIL_RUN[1]


def tail_direction(score):
    """三角指向，度，0 为正右、90 为正下。"""
    return (score['tail_start'] + score['tail_run'] / 2) * 360 / SECTORS % 360


def outward(score, cx, cy):
    """尾巴是否朝画面外侧。

    顶边中部以外的标记尾巴朝正上而不是朝画面中心的反方向，所以按象限逐轴判断：
    任一轴不能明显指回中心，且至少一轴明显指向外侧。
    """
    radians = np.deg2rad(tail_direction(score))
    tx, ty = np.cos(radians), np.sin(radians)
    sx, sy = np.sign(cx - CLIENT_SIZE[0] / 2), np.sign(cy - CLIENT_SIZE[1] / 2)
    along = (tx * sx, ty * sy)
    return min(along) >= OUTWARD_BACK and max(along) >= OUTWARD_MIN


def ring_verified(score):
    """验证原始掩码的白环覆盖和亮像素占比；背景处理前后使用同一组判据。"""
    return (score is not None and score['coverage'] >= RING_COVERAGE
            and RING_FILL[0] <= score['fill'] <= RING_FILL[1])


def accepted(score, cx, cy):
    """完整的细白环，带一段朝外的连续高亮尾巴，其余环外一圈都暗。"""
    return ring_verified(score) and tail_verified(score) and outward(score, cx, cy)


def response_map(mask):
    """半分辨率上的环带、环内圆盘与环外一圈的模板响应。"""
    small = cv2.resize(mask.astype(np.float32), None, fx=1 / SCALE, fy=1 / SCALE, interpolation=cv2.INTER_AREA)
    return tuple(cv2.filter2D(small, -1, kernel, borderType=cv2.BORDER_CONSTANT)
                 for kernel in (KERNEL, INNER, OUTER_KERNEL))


def peaks(mask):
    """细环区间内、与环外有对比的响应局部极大值，按对比从高到低给出全分辨率圆心。"""
    response, inner, outer = response_map(mask)
    local = cv2.dilate(response, np.ones((5, 5), np.uint8))
    contrast = response - outer
    selected = ((response >= RESPONSE[0]) & (response <= RESPONSE[1]) & (inner <= INNER_MAX)
                & (response >= local) & (contrast >= CONTRAST))
    ys, xs = np.nonzero(selected)
    order = np.argsort(-contrast[ys, xs])[:PEAKS]
    return [(int(xs[i]) * SCALE + SCALE // 2, int(ys[i]) * SCALE + SCALE // 2) for i in order]


def refine(mask, cx, cy):
    """在候选圆心周围按 4、2、1 像素逐级搜索环覆盖最高、环带占比最接近典型值的位置。

    不把“能否通过检验”放进排序：让精修去找一个勉强能过的落点，会把残缺的圆形场景物也放进来。
    """
    best = None
    for step in (4, 2, 1):
        base = (cx, cy) if best is None else (best[1], best[2])
        for dy in (-step, 0, step):
            for dx in (-step, 0, step):
                x, y = base[0] + dx, base[1] + dy
                score = measure(mask, x, y)
                if score is None:
                    continue
                rank = (score['coverage'], -abs(score['fill'] - FILL_TYPICAL))
                if best is None or rank > best[0]:
                    best = (rank, x, y, score)
    return best


def separate_tail(mask, cx, cy):
    """按亮区连通性区分三角与场景背景，返回原有扇区判据使用的三项证据。

    白环不参与连通分析。延伸到取样外缘或实际画面边缘的亮区不计入尾巴证据。
    调用方须保证原白环和环外扇区均在画面内；只裁掉超出画面的远端背景取样。
    """
    reach = BACKGROUND_REACH
    height, width = mask.shape
    left, top = max(0, cx - reach), max(0, cy - reach)
    right, bottom = min(width, cx + reach + 1), min(height, cy + reach + 1)
    sample = np.s_[top - cy + reach:bottom - cy + reach, left - cx + reach:right - cx + reach]
    patch = mask[top:bottom, left:right] & BACKGROUND_ANNULUS[sample]
    edge = BACKGROUND_EDGE[sample].copy()
    if top == 0:
        edge[0] = True
    if bottom == height:
        edge[-1] = True
    if left == 0:
        edge[:, 0] = True
    if right == width:
        edge[:, -1] = True
    count, labels = cv2.connectedComponents(patch.astype(np.uint8), connectivity=8)
    foreground = np.ones(count, bool)
    foreground[0] = False
    foreground[labels[edge]] = False
    hits = np.zeros(SECTORS, bool)
    hits[BACKGROUND_SECTOR[sample][BACKGROUND_OUTER[sample] & foreground[labels]]] = True
    run, start = longest_run(hits)
    return dict(outer_coverage=float(hits.mean()), tail_run=run, tail_start=start)


def triangular_tip(mask, cx, cy, direction):
    """在原始像素上验证朝外窄尖和暗隙，约束亮背景分离后的尾巴不得来自圆形场景物。

    从扇区估算的方向允许小角度误差，沿半径也允许圆心拟合及像素取整引入的小偏差。
    匹配强度仅用于同一候选圆附近精定位，缺少亮芯或暗隙时返回 None。
    贴边时要求该方向的尖端及全部取样像素仍在画面内，避免用屏外像素填补暗隙。
    """
    angle = np.deg2rad(direction + np.arange(-10., 11., 5.))[:, None, None, None]
    radius = _tip_r + np.array([-2., 0., 2.])[:, None, None]
    cosine, sine = np.cos(angle), np.sin(angle)
    x = np.rint(cx + cosine * radius - sine * _tip_t).astype(np.intp)
    y = np.rint(cy + sine * radius + cosine * _tip_t).astype(np.intp)
    height, width = mask.shape
    visible = True
    if min(cx, cy, width - 1 - cx, height - 1 - cy) < BACKGROUND_REACH:
        in_frame = (0 <= x) & (x < width) & (0 <= y) & (y < height)
        end_x = np.rint(cx + TIP_REACH * cosine[:, :, 0, 0])
        end_y = np.rint(cy + TIP_REACH * sine[:, :, 0, 0])
        visible = (in_frame.all(axis=(-2, -1)) & (0 <= end_x) & (end_x < width)
                   & (0 <= end_y) & (end_y < height))
        x, y = x.clip(0, width - 1), y.clip(0, height - 1)
    samples = mask[y, x]
    core = samples[..., TIP_CORE].mean(axis=-1)
    surrounding = (samples[..., TIP_GAP].mean(axis=-1) + samples[..., TIP_SIDES].mean(axis=-1)) / 2
    strong = visible & (core >= .85) & (surrounding <= .25)
    return float(np.max((core - surrounding)[strong])) if np.any(strong) else None


def portrait_detail(gray, cx, cy):
    """要求头像环内有分布广的灰度细节，排除凹槽和圆柱类近乎平坦的场景圆斑。

    仅按内圈灰度的局部变化计数，不依赖角色配色、头像内容或历史参考。
    """
    reach = PORTRAIT_REACH
    patch = gray[cy - reach:cy + reach + 1, cx - reach:cx + reach + 1]
    detail = np.abs(cv2.Laplacian(patch, cv2.CV_16S))
    return bool(np.mean(detail[PORTRAIT_INTERIOR] > 25) >= .35)


def fine_ring(mask, cx, cy):
    """用窄白线和外侧暗隙复核低纹理头像，避免把宽白边或椭圆凹槽当作头像。

    至少 95% 的方向须在实测环半径附近见白，且至少六成方向同时有暗隙。
    该证据只替代头像内圈细节检查，调用方仍须通过原有环带和三角验证。
    """
    samples = mask[cy + _ring_y, cx + _ring_x]
    narrow = samples[:, :5].any(axis=1)
    outside = samples[:, 5:].any(axis=1)
    return bool(narrow.mean() >= RING_COVERAGE and (narrow & ~outside).mean() >= .60)


def bright_background_marker(image, mask):
    """在亮边压低环带对比时，用圆轮廓提名、原白环和分离后的三角共同确认。

    半分辨率圆拟合只产生候选，既不能替代原判据，也不能直接作为点击点。
    有两个不同位置通过全部验证时放弃本帧。原生回正仍会另取一帧复核。
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, None, fx=1 / SCALE, fy=1 / SCALE, interpolation=cv2.INTER_AREA)
    circles = cv2.HoughCircles(small, cv2.HOUGH_GRADIENT, 1, RADIUS / SCALE, param1=120, param2=18,
                               minRadius=14, maxRadius=18)
    if circles is None:
        return None
    # 环外使用稍高的白色亮度下限，先断开把三角边缘与背景连成一片的灰白细线。
    outer = bright(image, minimum=210)
    height, width = mask.shape
    found = None
    for x, y, _ in circles[0, :PEAKS] * SCALE:
        cx, cy = round(float(x)), round(float(y))
        best = None
        for py in range(max(REACH, cy - 4), min(height - REACH, cy + 5)):
            for px in range(max(REACH, cx - 4), min(width - REACH, cx + 5)):
                score = measure(mask, px, py)
                if not ring_verified(score):
                    continue
                score.update(separate_tail(outer, px, py))
                if not accepted(score, px, py):
                    continue
                tip = triangular_tip(mask, px, py, tail_direction(score))
                if tip is None or not (portrait_detail(gray, px, py) or fine_ring(mask, px, py)):
                    continue
                rank = (tip, score['coverage'], -abs(score['fill'] - FILL_TYPICAL))
                if best is None or rank > best[0]:
                    best = (rank, px, py, score)
        if best is not None:
            if found is not None:
                return None
            found = best
    return found


def squad_offscreen(image, *, retry_bright_background=False):
    """返回小队离屏标记，没有则 None。

    image 为 1776×999 的 BGR 客户区截图。返回 center（点击点）、radius、direction（三角指向，
    度，0 为正右、90 为正下）与 coverage、fill 证据；多个候选取环覆盖最高、占比最接近典型值的。
    retry_bright_background 供找不到场景小队箭头的回正帧补查，普通观测保留原有识别路径。
    """
    if image is None or image.ndim != 3 or image.shape[1::-1] != CLIENT_SIZE:
        raise ValueError('小队离屏标记识别需要 1776×999 的 BGR 客户区截图。')
    mask = bright(image)
    best = None
    for cx, cy in peaks(mask):
        refined = refine(mask, cx, cy)
        if refined is None:
            continue
        rank, x, y, score = refined
        if not accepted(score, x, y) or (best is not None and rank <= best[0]):
            continue
        best = (rank, x, y, score)
    if best is None and retry_bright_background:
        best = bright_background_marker(image, mask)
    if best is None:
        return None
    _, cx, cy, score = best
    return dict(center=[float(cx), float(cy)], radius=RADIUS, direction=round(tail_direction(score), 1),
                coverage=round(score['coverage'], 3), fill=round(score['fill'], 3))
