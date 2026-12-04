# 坎村挂机脚本为双弓组队脚本，支持多组队伍并行挂机，各组使用独立线程与停止信号，互不干扰。

import os
import random
import schedule
import threading
import time
from typing import Any

import cv2
import numpy as np
import pyautogui

import coordinates
import rectangles
from digit_match import grab_region_gray
from get_hp_mp_coordinate import get_location, read_hp_mp
from log_utils import log
from toast_notifier import ToastNotifier
from window_utils import (
    activate_window,
    find_first_window,
    get_window_rect,
    grab_region_rgb,
    to_absolute,
)

# cv2 为二进制扩展，类型存根不完整，静态分析易误报；别名标注为 Any 后按实际运行处理
_cv2: Any = cv2

# 人物随机遇敌中心点坐标（两组共用）
center_position = (20, 31)
# 人物随机走动遇敌的范围，即允许人物随机走动到离中心点坐标的差值为5，
# 例：中心点坐标(20,31)，则人物可以走动的范围为 (15,26) -> (25, 36)
random_move_size = 4

# 队伍配置：label 为组标识（用于日志/弹窗区分），primary 主角色，secondary 副角色
TEAMS = [
    {"label": "一组", "primary": "申留真", "secondary": "李彩领"},
    {"label": "二组", "primary": "Lia", "secondary": "申侑娜"},
]

# 小地图标题栏模板路径与打开判定相似度下限（CCOEFF_NORMED，越大越相似）
MINIMAP_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "minimap.png")
# 滑动匹配取最佳分后，达到该相似度即视为小地图已打开（实测打开约 0.74，关闭约 0.25）
MINIMAP_MATCH_THRESHOLD = 0.55
# 模板匹配允许的横向/纵向错位容差（像素），吸收窗口边框导致的 1~2px 偏移
MINIMAP_MATCH_PAD = 2
# 小地图未打开时按 Ctrl+S 的重试次数与每次等待刷新秒数
MINIMAP_OPEN_RETRY = 3
OPEN_MAP_DELAY = 1.5

# 等待画面 / 战斗画面模板路径
WAITING_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "waiting.png")
BATTLE_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "battle.png")
# 战斗画面模板匹配相似度下限（战斗正例样本待实测，先取保守值便于后续校准）
STAGE_MATCH_THRESHOLD = 0.60
# 等待画面模板匹配相似度下限：实测等待帧离线 1.000、实时 0.703；小地图关闭/结算帧 ≤0.219，取中间偏下留双边余量
WAITING_MATCH_THRESHOLD = 0.50
STAGE_MATCH_PAD = 2

# 结算画面判定：截取弹窗标题条横带，统计米黄色像素占比，占比达标即认定为结算画面（排他，不可能是其他画面）
SETTLEMENT_CREAM_RATIO = 0.15
# 米黄底色规则：高 R、次高 G、B 明显偏低，且 R-B 差值大于阈值
CREAM_MIN_R = 200
CREAM_MIN_G = 185
CREAM_MAX_B = 200
CREAM_MIN_RB_DIFF = 25

# 状态轮询间隔（秒）；结算画面点击中心点后等待回到等待画面的超时（秒）
POLL_INTERVAL = 1.0
SETTLEMENT_WAIT_TIMEOUT = 3.0
# 点击遇敌后等待进入战斗的超时（秒）：超时仍留在等待画面则下一轮重新点击
ENCOUNTER_WAIT_TIMEOUT =6
# 战斗画面最长等待结算的秒数（超时仍未出结算则记日志，继续下一轮判定）
BATTLE_WAIT_TIMEOUT = 120.0
# 归位走位的最大步数，避免方向异常时死循环
WALK_MAX_STEPS = 8

# 被系统传送走后的判定范围：东 43~47 且 南 0~61
TELEPORT_EAST_MIN, TELEPORT_EAST_MAX = 43, 47
TELEPORT_SOUTH_MIN, TELEPORT_SOUTH_MAX = 0, 61
# 回村外路线：先对齐东 45，再对齐南 59，最后一路往西到东 < 30 出门
VILLAGE_TARGET_EAST = 45
VILLAGE_TARGET_SOUTH = 59
VILLAGE_DOOR_EAST = 30
# 回村外走位步数上限，避免方向异常时死循环
VILLAGE_WALK_MAX_STEPS = 100

# 等待画面血蓝安全值：任一窗口当前生命或魔法低于该值即停止本组补充
HP_SAFE_VALUE = 200
MP_SAFE_VALUE = 100

# ============ 定时丢垃圾卡片 ============
# 每隔多少秒执行一轮开包丢卡（5 分钟）
DROP_INTERVAL = 300
# 第一轮丢卡的首次延迟：脚本启动后 10 分钟才执行第一次，之后按 DROP_INTERVAL 周期执行
DROP_FIRST_INTERVAL = 600
# 垃圾卡 / 空槽模板路径
SILVER_CARD_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "items", "silver_card.png")
NORMAL_CARD_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "items", "normal_card.png")
NOTHING_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "items", "nothing.png")
# 卡片/空槽模板匹配相似度下限（CCOEFF_NORMED，实测：真卡片 0.99、空槽 0.93、宝石 ≤0.50）
CARD_MATCH_THRESHOLD = 0.70
NOTHING_MATCH_THRESHOLD = 0.70
# 游戏里卡片图标的尺寸与倾角是固定的，模板按原始像素直接滑窗即可对位，
# 不能缩放到格子尺寸（那样会把 46x46 的模板压成 45x45，实测 0.99 掉到 0.86）
SLOT_MATCH_PAD = 4
# 模板分不够但形状像卡片的兜底：卡片是细长斜矩形，宝石/药水等是圆或方。
# 固定尺寸模板命中充足（真卡片 0.99），这条只在卡片被遮挡/堆叠数字盖住等异常情况下兜底
CARD_GRAY_SCORE = 0.50
CARD_SHAPE_ASPECT = 1.35
CARD_SHAPE_CIRCULARITY = 0.75
# 求格子前景用的内缩像素与“与背景色的欧氏距离”阈值
SLOT_FG_INSET = 4
SLOT_FG_DISTANCE = 45
# 背包格子的米黄底色（实测 RGB 253,247,231）：用它判断“这块区域是不是背包界面”
BAG_CELL_BG_RGB = (253, 247, 231)
# 单格米黄底色占比下限：实测背包打开时每格 >= 0.63（空槽 0.99、格里有物品 0.63~0.83）；
# 背包关闭时这片区域是场景画面，米黄占比 <= 0.05
BAG_SLOT_CREAM_RATIO = 0.50
# 20 格里至少这么多格是米黄底，才认定背包真的打开了
BAG_OPEN_SLOT_COUNT = 15
# 单格“有物品”判据：与背景色差异超阈值的像素占比（空格约 0，有物品 >= 0.05）
SLOT_CONTENT_RATIO = 0.05
# 背包面板抓取区域（窗口相对坐标）：一次抓整块再按格子切，比逐格抓省很多时间
BAG_PANEL_REGION = {"left": 350, "top": 160, "right": 625, "bottom": 400}
# 丢弃落点（窗口相对坐标）：把格子里的卡片拖到此处再次点击完成丢弃
DROP_POINT = (254, 120)
# 备用丢弃落点：地图会滚动，固定落点偶尔落在墙壁/遮挡物上导致丢不掉，失败时依次换点重试
DROP_POINT_FALLBACKS = ((300, 150), (240, 175))
# 单个格子最多尝试丢弃几次（每次失败换一个落点），避免一张卡没丢成就留到下一轮
DROP_SLOT_MAX_ATTEMPTS = 3
# 丢弃点击后等待物品落地/界面刷新的秒数（校验前留足时间，避免读到「已拿起」的残影误判失败）
DROP_SETTLE_DELAY = 1.0
# 打不开背包或识别不到任何格子内容时的重开次数
BAG_OPEN_RETRY = 2
# 单页最多复扫几遍：丢卡后物品可能挪位，一遍扫完还有垃圾就再扫一遍确认无遗漏
BAG_SCAN_MAX_PASSES = 3
# 打开背包后等待界面刷新的秒数
BAG_OPEN_DELAY = 1.0
# 单击垃圾格子后的停留秒数；拖到落点后再次点击前的停留秒数
SLOT_CLICK_DELAY = 0.5
DROP_POINT_DELAY = 0.5
# 输入 /0 后等待回到等待画面的超时（秒）
DISCARD_WAIT_TIMEOUT = 120.0
# 额外丢卡阈值：全部角色魔力（当前魔法值）均小于该值时，先额外执行一轮丢卡
MP_LOW_THRESHOLD = 1000
# 背包翻页点（窗口相对坐标）：右下角翻到下一页、左下角翻回第一页
BAG_PAGE_NEXT_POINT = (500, 183)
BAG_PAGE_FIRST_POINT = (480, 184)
# 每次翻页点击后等待界面刷新的秒数
BAG_PAGE_TURN_DELAY = 0.6

# 背包 20 个格子区域常量名（行优先：第一行到第四行，每行第一到第五格）
BAG_SLOT_NAMES = [
    "FIRST_LINE_FIRST_ITEM", "FIRST_LINE_SECOND_ITEM", "FIRST_LINE_THIRD_ITEM",
    "FIRST_LINE_FOURTH_ITEM", "FIRST_LINE_FIFTH_ITEM",
    "SECOND_LINE_FIRST_ITEM", "SECOND_LINE_SECOND_ITEM", "SECOND_LINE_THIRD_ITEM",
    "SECOND_LINE_FOURTH_ITEM", "SECOND_LINE_FIFTH_ITEM",
    "THIRD_LINE_FIRST_ITEM", "THIRD_LINE_SECOND_ITEM", "THIRD_LINE_THIRD_ITEM",
    "THIRD_LINE_FOURTH_ITEM", "THIRD_LINE_FIFTH_ITEM",
    "FOURTH_LINE_FIRST_ITEM", "FOURTH_LINE_SECOND_ITEM", "FOURTH_LINE_THIRD_ITEM",
    "FOURTH_LINE_FOURTH_ITEM", "FOURTH_LINE_FIFTH_ITEM",
]

# 挂机状态枚举（字符串标识）
STAGE_WAITING = "waiting"  # 等待画面
STAGE_BATTLE = "battle"                # 战斗画面
STAGE_SETTLEMENT = "settlement"        # 结算画面
STAGE_UNKNOWN = "unknown"              # 三态均未匹配

# 各状态模板灰度图缓存：路径 -> 原始灰度图（多线程只读共享）
_template_cache: dict[str, Any] = {}

# 弹窗通知实例
notifier = ToastNotifier()

# 场景操作锁：多组线程共用同一套鼠标键盘，同一时刻只允许一组在场景里走位/点击，
# 否则两组同时被系统传送时会互相抢鼠标，把对方的回村路线点乱
_scene_lock = threading.Lock()


def _acquire_scene_lock(stop_event, label, reason) -> bool:
    """带停止信号地获取场景操作权；等待期间只轮询，不碰鼠标键盘。

    :param reason: 取锁用途（用于日志，如「回村走位」「点击遇敌」）
    :return: True 表示已拿到锁，调用方必须在 finally 中 _scene_lock.release()；
        False 表示等待过程中收到本组停止信号。
    """
    waiting_logged = False
    while not stop_event.is_set():
        if _scene_lock.acquire(blocking=False):
            if waiting_logged:
                log(f"[{label}] 场景操作权已空出，继续{reason}", color="green")
            return True
        if not waiting_logged:
            log(f"[{label}] 另一组正在操作场景，等待其完成后再{reason}", color="yellow")
            waiting_logged = True
        time.sleep(POLL_INTERVAL)
    return False


def _click(x, y, move_delay: float = 0.5, click_delay: float = 1.0):
    """在指定绝对坐标点击。

    不启动鼠标回弹锁定线程：点击前后不把光标拉回固定位置，用户可自由操作鼠标。
    move_delay 为移动到目标点后的停留秒数，click_delay 为点击后的停留秒数（均允许小数）。
    """
    pyautogui.moveTo(x, y)
    time.sleep(move_delay)
    pyautogui.click(x, y)
    time.sleep(click_delay)


def _load_gray_template(path):
    """读取并缓存灰度模板；文件缺失时返回 None。"""
    if path not in _template_cache:
        gray = _cv2.imread(path, _cv2.IMREAD_GRAYSCALE)
        _template_cache[path] = gray
    return _template_cache[path]


def _stage_template(path, size):
    """加载状态模板并缩放到截图区域尺寸；模板缺失时返回 None。"""
    gray = _load_gray_template(path)
    if gray is None:
        return None
    if (gray.shape[1], gray.shape[0]) == size:
        return gray
    return _cv2.resize(gray, size, interpolation=_cv2.INTER_AREA)


def _best_match_score(gray, template) -> float:
    """区域四周补边后滑动模板取最佳匹配分，容忍窗口边框导致的 1~2px 错位。"""
    pad = STAGE_MATCH_PAD
    padded = _cv2.copyMakeBorder(gray, pad, pad, pad, pad, _cv2.BORDER_REPLICATE)
    result = _cv2.matchTemplate(padded, template, _cv2.TM_CCOEFF_NORMED)
    return float(result.max())


def _stage_match(hwnd, region, tpl_path) -> float:
    """截取窗口相对区域并与指定模板滑动比对，返回最佳匹配分（模板缺失返回 -1）。"""
    gray = grab_region_gray(hwnd, region)
    size = (region["right"] - region["left"], region["bottom"] - region["top"])
    template = _stage_template(tpl_path, size)
    if template is None:
        log(f"状态模板缺失：{tpl_path}", color="red")
        return -1.0
    return _best_match_score(gray, template)


def random_walk_range():
    """根据中心点与 random_size 计算随机走动范围，返回 ((最小东, 最小南), (最大东, 最大南))。"""
    cx, cy = center_position
    return (cx - random_move_size, cy - random_move_size), (cx + random_move_size, cy + random_move_size)


def is_minimap_open(hwnd) -> bool:
    """截取 MINIMAP 标题栏区域并与模板滑动比对，相似度达标即视为小地图已打开。"""
    region = rectangles.MINIMAP
    gray = grab_region_gray(hwnd, region)
    size = (region["right"] - region["left"], region["bottom"] - region["top"])
    template = _stage_template(MINIMAP_TPL_PATH, size)
    if template is None:
        log(f"小地图模板缺失：{MINIMAP_TPL_PATH}", color="red")
        return False
    score = _best_match_score(gray, template)
    return score >= MINIMAP_MATCH_THRESHOLD


def ensure_minimap_open(hwnd) -> bool:
    """确保小地图已打开：未打开则按 Ctrl+S 呼出，等待刷新后重新判定，重试若干次。"""
    if is_minimap_open(hwnd):
        return True

    for _ in range(MINIMAP_OPEN_RETRY):
        log("小地图未打开，按 Ctrl+S 打开小地图", color="yellow")
        activate_window(hwnd)
        time.sleep(1)
        # 点击脚下，确保获取窗口
        rect = get_window_rect(hwnd)
        _click(rect[0] + 320, rect[1] + 266)
        time.sleep(1)
        pyautogui.hotkey("ctrl", "s", interval=0.3)
        time.sleep(OPEN_MAP_DELAY)
        if is_minimap_open(hwnd):
            log("小地图已打开", color="green")
            return True

    log("多次尝试后小地图仍未打开", color="red")
    return False


# ============ 三态画面判定 ============

def _cream_mask(arr) -> np.ndarray:
    """RGB 数组生成米黄底色布尔掩码：高 R、次高 G、B 明显偏低且 R-B 差值达标。"""
    r = arr[:, :, 0].astype(int)
    g = arr[:, :, 1].astype(int)
    b = arr[:, :, 2].astype(int)
    return (r >= CREAM_MIN_R) & (g >= CREAM_MIN_G) & (b <= CREAM_MAX_B) & ((r - b) >= CREAM_MIN_RB_DIFF)


def is_settlement(hwnd) -> bool:
    """截取结算弹窗标题条横带，米黄像素占比达标即判定为结算画面。

    标题条米黄底是结算弹窗独有特征：占比达标即认定为结算，不可能是战斗或等待画面，
    后续不再做模板判定。
    """
    arr = grab_region_rgb(hwnd, rectangles.SETTLEMENT_STRIP)
    ratio = float(_cream_mask(arr).mean())
    return ratio >= SETTLEMENT_CREAM_RATIO


def is_battle(hwnd) -> bool:
    """截取 BATTLE 区域并与 battle.png 比对，达标判定为战斗画面。"""
    score = _stage_match(hwnd, rectangles.BATTLE, BATTLE_TPL_PATH)
    return score >= STAGE_MATCH_THRESHOLD


def is_waiting(hwnd) -> bool:
    """截取 WAITING 区域并与 waiting.png 比对，达标判定为等待画面。"""
    score = _stage_match(hwnd, rectangles.WAITING, WAITING_TPL_PATH)
    return score >= WAITING_MATCH_THRESHOLD


def detect_stage(hwnd) -> str:
    """按优先级判定当前画面阶段，返回 STAGE_* 标识；三态均不匹配时返回 STAGE_UNKNOWN。

    判定顺序（前一级命中即短路返回，不再走后续判定）：
    1) 结算：标题条米黄占比达标即结算画面（排他，不可能是其他画面）；
    2) 战斗中：battle 模板匹配达标；
    3) 等待：waiting 模板匹配达标。
    """
    if is_settlement(hwnd):
        return STAGE_SETTLEMENT
    if is_battle(hwnd):
        return STAGE_BATTLE
    if is_waiting(hwnd):
        return STAGE_WAITING
    return STAGE_UNKNOWN


def wait_for_stage(hwnd, target_stages, stop_event, timeout: float | None = None) -> str:
    """轮询直到进入目标阶段之一；超时或本组停止信号置位时返回最后一次判定的阶段。"""
    start = time.time()
    stage = detect_stage(hwnd)
    while not stop_event.is_set() and stage not in target_stages:
        if timeout is not None and time.time() - start > timeout:
            break
        time.sleep(POLL_INTERVAL)
        stage = detect_stage(hwnd)
    return stage


# ============ 挂机动作 ============

def _random_region_point(region):
    """在给定相对矩形区域内随机取一个点，返回 (rel_x, rel_y)。"""
    rel_x = random.randint(region["left"], region["right"])
    rel_y = random.randint(region["top"], region["bottom"])
    return rel_x, rel_y


def click_random_encounter(hwnd, label):
    """在 AUTO_FIGHT 区域内随机点击一个点，触发随机遇敌进入战斗。"""
    rect = get_window_rect(hwnd)
    rel_x, rel_y = _random_region_point(rectangles.AUTO_FIGHT)
    abs_x, abs_y = to_absolute(rect, (rel_x, rel_y))
    log(f"[{label}] 等待画面，点击场景 ({rel_x}, {rel_y}) 尝试遇敌", color="green")
    _click(abs_x, abs_y)


def is_out_of_center(east: int, south: int) -> bool:
    """判断当前坐标与中心点的差值是否超出 random_move_size 范围。"""
    cx, cy = center_position
    return abs(east - cx) > random_move_size or abs(south - cy) > random_move_size


def _walk_step(hwnd, direction_point) -> None:
    """在场景内点击指定方向格点走一步；direction_point 为 None 时跳过。"""
    if direction_point is None:
        return
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, direction_point)
    _click(abs_x, abs_y)
    time.sleep(POLL_INTERVAL)


def walk_back_to_center(hwnd, label, stop_event) -> None:
    """偏离中心点范围后，按坐标偏差选择方向点击格点，逐步走回中心点附近。

    坐标只在等待画面读取：走一步后若已进入战斗/结算画面，则结束本次归位并交回主循环
    按阶段调度，不在战斗/结算界面读取坐标（该界面无坐标 HUD）。
    """
    cx, cy = center_position
    # 方向格点表：偏差方向 -> 对应场景点击点（一格、两格、三格、四格）
    east_points = (coordinates.EAST_ONE, coordinates.EAST_TWO,
                   coordinates.EAST_THREE, coordinates.EAST_FOUR)
    west_points = (coordinates.WEST_ONE, coordinates.WEST_TWO,
                   coordinates.WEST_TRHEE, coordinates.WEST_FOUR)
    north_points = (coordinates.NORTH_ONE, coordinates.NORTH_TWO,
                    coordinates.NORTH_THREE, coordinates.NORTH_FOUR)
    south_points = (coordinates.SOUTH_ONE, coordinates.SOUTH_TWO,
                    coordinates.SOUTH_THREE, coordinates.SOUTH_FOUR)

    for _ in range(WALK_MAX_STEPS):
        if stop_event.is_set():
            return
        # 丢卡轮次开始：立刻停手交还鼠标，避免与开包丢卡的点击互相抢操作
        if _suspend_event.is_set():
            log(f"[{label}] 丢卡轮次开始，暂停本次归位，丢卡结束后再继续", color="white")
            return
        # 坐标仅在等待画面读取；走一步后若已遇敌/出结算，交回主循环按阶段处理，不读坐标
        if detect_stage(hwnd) != STAGE_WAITING:
            log(f"[{label}] 已离开等待画面，暂停本次归位，交由主循环处理", color="white")
            return
        loc = get_location(hwnd)
        if loc is None:
            log(f"[{label}] 坐标读取失败，暂停本次归位，下一轮再判断", color="yellow")
            return
        east, south = loc
        dx, dy = east - cx, south - cy
        if not is_out_of_center(east, south):
            log(f"[{label}] 已回到中心点附近：东 {east} 南 {south}", color="green")
            return

        if dx > 0:  # 偏东，往西走
            _walk_step(hwnd, west_points[min(dx - 1, len(west_points) - 1)])
        elif dx < 0:  # 偏西，往东走
            _walk_step(hwnd, east_points[min(-dx - 1, len(east_points) - 1)])

        if dy > 0:  # 偏南，往北走
            _walk_step(hwnd, north_points[min(dy - 1, len(north_points) - 1)])
        elif dy < 0:  # 偏北，往南走
            _walk_step(hwnd, south_points[min(-dy - 1, len(south_points) - 1)])

    log(f"[{label}] 归位步数已达上限，请确认人物位置", color="yellow")


def is_teleported(east: int, south: int) -> bool:
    """判定当前坐标是否落在被系统传送走的区域（东 43~47 且 南 0~61）。"""
    return (TELEPORT_EAST_MIN <= east <= TELEPORT_EAST_MAX
            and TELEPORT_SOUTH_MIN <= south <= TELEPORT_SOUTH_MAX)


def walk_back_to_village(hwnd, label, stop_event) -> None:
    """被系统传送走后，按三段路线走回坎村门口：
    1) 先对齐东 45；2) 再对齐南 59；3) 最后一路往西到东 < 30 出门。

    坐标只在等待画面读取；中途遇敌/出结算则结束本次回村，交回主循环按阶段调度。
    """
    east_points = (coordinates.EAST_ONE, coordinates.EAST_TWO,
                   coordinates.EAST_THREE, coordinates.EAST_FOUR)
    west_points = (coordinates.WEST_ONE, coordinates.WEST_TWO,
                   coordinates.WEST_TRHEE, coordinates.WEST_FOUR)
    north_points = (coordinates.NORTH_ONE, coordinates.NORTH_TWO,
                    coordinates.NORTH_THREE, coordinates.NORTH_FOUR)
    south_points = (coordinates.SOUTH_ONE, coordinates.SOUTH_TWO,
                    coordinates.SOUTH_THREE, coordinates.SOUTH_FOUR)

    phase = 1  # 1 对齐东；2 对齐南；3 西行出门
    for _ in range(VILLAGE_WALK_MAX_STEPS):
        if stop_event.is_set():
            return
        # 丢卡轮次开始：立刻停手交还鼠标，避免与开包丢卡的点击互相抢操作
        if _suspend_event.is_set():
            log(f"[{label}] 丢卡轮次开始，暂停本次回村，丢卡结束后再继续", color="white")
            return
        # 坐标仅在等待画面读取；走一步后若已遇敌/出结算，交回主循环处理
        if detect_stage(hwnd) != STAGE_WAITING:
            log(f"[{label}] 已离开等待画面，暂停回村，交由主循环处理", color="white")
            return
        loc = get_location(hwnd)
        if loc is None:
            log(f"[{label}] 坐标读取失败，暂停回村，下一轮再判断", color="yellow")
            return
        east, south = loc

        if phase == 1:
            # 阶段一：对齐东 45
            if abs(east - VILLAGE_TARGET_EAST) <= 1:
                log(f"[{label}] 已对齐东 {east}，开始向南走到南 {VILLAGE_TARGET_SOUTH}", color="green")
                phase = 2
            elif east < VILLAGE_TARGET_EAST:
                dist = VILLAGE_TARGET_EAST - east
                _walk_step(hwnd, east_points[min(dist - 1, len(east_points) - 1)])
            else:
                dist = east - VILLAGE_TARGET_EAST
                _walk_step(hwnd, west_points[min(dist - 1, len(west_points) - 1)])
            continue

        if phase == 2:
            # 阶段二：对齐南 59
            if abs(south - VILLAGE_TARGET_SOUTH) <= 1:
                log(f"[{label}] 已对齐南 {south}，开始往西出门", color="green")
                phase = 3
            elif south < VILLAGE_TARGET_SOUTH:
                dist = VILLAGE_TARGET_SOUTH - south
                _walk_step(hwnd, south_points[min(dist - 1, len(south_points) - 1)])
            else:
                dist = south - VILLAGE_TARGET_SOUTH
                _walk_step(hwnd, north_points[min(dist - 1, len(north_points) - 1)])
            continue

        # 阶段三：一路往西，东坐标小于门口值即出门回村
        if east < VILLAGE_DOOR_EAST:
            log(f"[{label}] 已走出门口：东 {east} 南 {south}，回到坎村门口", color="green")
            return
        dist = east - VILLAGE_DOOR_EAST
        _walk_step(hwnd, west_points[min(dist - 1, len(west_points) - 1)])

    log(f"[{label}] 回村步数已达上限，请确认人物位置", color="yellow")


class Team:
    """一支独立挂机队伍：持有本组窗口句柄、独立停止信号与后台线程。

    各组之间不共享停止事件，某组血蓝越界只置位本组信号并退出本组循环，不影响其他组。
    """

    def __init__(self, label: str, primary_name: str, secondary_name: str):
        self.label = label
        self.primary_name = primary_name
        self.secondary_name = secondary_name
        self.primary_hwnd = None
        self.secondary_hwnd = None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def find_windows(self):
        """查找主、副角色窗口，回填句柄；未找到对应为 None。"""
        self.primary_hwnd = find_first_window(self.primary_name)
        self.secondary_hwnd = find_first_window(self.secondary_name)
        return self.primary_hwnd, self.secondary_hwnd

    def check_hp_mp_safe(self) -> bool:
        """读取本组双窗口当前生命/魔法，低于安全值则弹窗提示并停止本组。

        :return: True 表示两窗口血蓝均达标可继续；False 表示已触发本组停止。
        整屏血蓝均未识别（最大生命、最大魔法都为 0）视为 HUD 尚未刷新，本轮跳过、下一轮重读，
        不误判为低血低蓝。
        """
        unsafe = []
        for name, hwnd in (
            (self.primary_name, self.primary_hwnd),
            (self.secondary_name, self.secondary_hwnd),
        ):
            if hwnd is None:
                continue
            cur_hp, max_hp, cur_mp, max_mp = read_hp_mp(hwnd)
            if max_hp == 0 and max_mp == 0:
                log(f"[{self.label}] {name} 血蓝读取失败，本轮跳过，下一轮重读", color="yellow")
                continue
            log(f"[{self.label}] {name} 生命 {cur_hp}/{max_hp} 魔法 {cur_mp}/{max_mp}", color="white")
            # 记录本次成功读取的魔力值，作为丢卡判定时读取失败的兜底值
            if max_mp > 0:
                _remember_mp(name, cur_mp)
            if cur_hp < HP_SAFE_VALUE:
                unsafe.append(f"{name} 生命 {cur_hp}（安全值 {HP_SAFE_VALUE}）")
            if cur_mp < MP_SAFE_VALUE:
                unsafe.append(f"{name} 魔法 {cur_mp}（安全值 {MP_SAFE_VALUE}）")

        if not unsafe:
            return True

        detail = "；".join(unsafe)
        log(f"[{self.label}] 状态不足，停止本组：{detail}", color="red")
        notifier.warn(f"状态不足（{self.label}）", f"{detail}\n请补充生命/魔法后重新执行脚本。")
        self.stop_event.set()
        return False

    def _settlement_done(self) -> None:
        """处于结算画面：点击中心点立刻结束结算，等待回到等待画面。"""
        log(f"[{self.label}] 进入结算画面，点击中心点快速跳过", color="green")
        if _acquire_scene_lock(self.stop_event, self.label, "点击结算"):
            try:
                rect = get_window_rect(self.primary_hwnd)
                abs_x, abs_y = to_absolute(rect, coordinates.CENTER)
                _click(abs_x, abs_y)
            finally:
                _scene_lock.release()
        wait_for_stage(self.primary_hwnd, (STAGE_WAITING,), self.stop_event, SETTLEMENT_WAIT_TIMEOUT)

    def _teleport_recover(self) -> None:
        """被系统传送后的回村恢复：全局串行，同一时刻只允许一组操作鼠标。

        本组取得场景操作权后一路走回坎村门口；回到门口若仍在等待画面，立即点一次遇敌并等
        进入战斗/结算，确认本组已经进战（不再需要用鼠标）后才放开操作权，让另一组被传送的
        队伍接着移动，避免两组同时走位互相抢鼠标把路线点乱。
        """
        if not _acquire_scene_lock(self.stop_event, self.label, "回村走位"):
            return
        try:
            walk_back_to_village(self.primary_hwnd, self.label, self.stop_event)
            if self.stop_event.is_set():
                return
            # 丢卡轮次已开始：不再点遇敌，先把手交还给丢卡流程
            if _suspend_event.is_set():
                return
            # 已走到门口但仍在等待画面：先点一次遇敌，等真的进战（或出结算）再放开鼠标
            if detect_stage(self.primary_hwnd) == STAGE_WAITING:
                activate_window(self.primary_hwnd)
                click_random_encounter(self.primary_hwnd, self.label)
                wait_for_stage(self.primary_hwnd, (STAGE_BATTLE, STAGE_SETTLEMENT),
                               self.stop_event, ENCOUNTER_WAIT_TIMEOUT)
        finally:
            _scene_lock.release()

    def _walk_to_center_exclusive(self) -> None:
        """偏离中心点时的归位走位：与回村共用场景操作权，避免两组同时走位互相抢鼠标。"""
        if not _acquire_scene_lock(self.stop_event, self.label, "归位走位"):
            return
        try:
            walk_back_to_center(self.primary_hwnd, self.label, self.stop_event)
        finally:
            _scene_lock.release()

    def _loop(self) -> None:
        """本组后台挂机主循环：按画面阶段调度 等待 -> 战斗 -> 结算 -> 等待。"""
        try:
            while not self.stop_event.is_set():
                # 丢卡轮次期间挂机被挂起：在此等待恢复，恢复或收到停止信号后再继续
                while _suspend_event.is_set() and not self.stop_event.is_set():
                    time.sleep(POLL_INTERVAL)
                if self.stop_event.is_set():
                    break
                stage = detect_stage(self.primary_hwnd)
                log(f"[{self.label}] 当前画面阶段：{stage}")

                if stage == STAGE_WAITING:
                    # 进入等待画面先校验本组双窗口血蓝，低于安全值则弹窗并停止本组
                    if not self.check_hp_mp_safe():
                        break
                    # 结算回到等待后，先判断是否偏离中心点；偏离则归位，未偏离再随机点击遇敌
                    loc = get_location(self.primary_hwnd)
                    if loc is None:
                        log(f"[{self.label}] 坐标读取失败，本轮跳过，下一轮重读", color="yellow")
                        continue
                    east, south = loc
                    log(f"[{self.label}] 当前坐标：东 {east} 南 {south}")
                    if is_teleported(east, south):
                        log(f"[{self.label}] 坐标疑似被系统传送，开始走回坎村门口", color="yellow")
                        # 走位 + 门口遇敌全程独占鼠标，进战后才让另一组被传送的队伍开始移动
                        self._teleport_recover()
                        continue
                    if is_out_of_center(east, south):
                        log(f"[{self.label}] 偏离中心点范围，开始走回中心点", color="green")
                        self._walk_to_center_exclusive()
                        continue
                    # 常规遇敌点击：短暂独占场景操作权，避免点进另一组正在走的路线里
                    if not _acquire_scene_lock(self.stop_event, self.label, "点击遇敌"):
                        break
                    try:
                        activate_window(self.primary_hwnd)
                        click_random_encounter(self.primary_hwnd, self.label)
                    finally:
                        _scene_lock.release()
                    # 点击后等待进入战斗（或直接出结算），避免重复点击；超时未进战则下一轮重点
                    wait_for_stage(self.primary_hwnd, (STAGE_BATTLE, STAGE_SETTLEMENT),
                                   self.stop_event, ENCOUNTER_WAIT_TIMEOUT)

                elif stage == STAGE_BATTLE:
                    # 战斗画面不做操作，等待结算画面出现
                    log(f"[{self.label}] 战斗中，等待结算画面", color="white")
                    wait_for_stage(self.primary_hwnd, (STAGE_SETTLEMENT, STAGE_WAITING),
                                   self.stop_event, BATTLE_WAIT_TIMEOUT)

                elif stage == STAGE_SETTLEMENT:
                    self._settlement_done()

                else:
                    # 三态均未识别，短暂等待后重新判定
                    time.sleep(POLL_INTERVAL)
        except Exception as exc:
            log(f"[{self.label}] 挂机循环异常退出：{exc}", color="red")

    def start(self) -> None:
        """启动本组后台挂机线程。"""
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """停止本组后台挂机线程。"""
        self.stop_event.set()


# ============ 定时丢垃圾卡片动作 ============

def _slot_center(region):
    """返回格子区域中心点的窗口相对坐标。"""
    cx = (region["left"] + region["right"]) // 2
    cy = (region["top"] + region["bottom"]) // 2
    return cx, cy


def _slot_color_stats(panel_rgb, region) -> tuple[float, float]:
    """按格子矩形从整块面板图切片，返回 (米黄底色占比, 内容像素占比)。"""
    x0 = region["left"] - BAG_PANEL_REGION["left"]
    y0 = region["top"] - BAG_PANEL_REGION["top"]
    patch = panel_rgb[y0:y0 + (region["bottom"] - region["top"]),
                      x0:x0 + (region["right"] - region["left"])]
    if patch.size == 0:
        return 0.0, 0.0
    inner = patch[SLOT_FG_INSET:patch.shape[0] - SLOT_FG_INSET, SLOT_FG_INSET:patch.shape[1] - SLOT_FG_INSET]
    diff = inner.astype(np.float32) - np.array(BAG_CELL_BG_RGB, dtype=np.float32)
    dist = np.sqrt((diff * diff).sum(axis=2))
    return float((dist < 25).mean()), float((dist > SLOT_FG_DISTANCE).mean())


def _slot_blob_shape(rgb):
    """求格子内物品前景的最小外接矩形形状特征，返回 (前景像素数, 长宽比, 圆度)。

    以格子四周一圈的中位色作为背景色，与背景色差异超过阈值的像素算前景；再取面积最大的
    轮廓做最小外接旋转矩形。实测：宝石为 1.00~1.23 长宽比、圆度 >= 0.89；
    卡片（含带堆叠数量的）为 1.38~1.42 长宽比、圆度 <= 0.80。
    """
    height, width = rgb.shape[:2]
    inner = rgb[SLOT_FG_INSET:height - SLOT_FG_INSET, SLOT_FG_INSET:width - SLOT_FG_INSET].astype(np.int16)
    ring = np.concatenate([
        inner[0:2].reshape(-1, 3), inner[-2:].reshape(-1, 3),
        inner[:, 0:2].reshape(-1, 3), inner[:, -2:].reshape(-1, 3),
    ])
    background = np.median(ring, axis=0)
    mask = (np.linalg.norm(inner - background, axis=2) > SLOT_FG_DISTANCE).astype(np.uint8)
    area = int(mask.sum())
    if area < 40:
        return area, 0.0, 0.0
    mask = _cv2.morphologyEx(mask, _cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
    contours, _ = _cv2.findContours(mask, _cv2.RETR_EXTERNAL, _cv2.CHAIN_APPROX_SIMPLE)
    biggest = max(contours, key=_cv2.contourArea)
    (side_a, side_b) = _cv2.minAreaRect(biggest)[1]
    long_side, short_side = max(side_a, side_b), min(side_a, side_b)
    if short_side < 1e-6:
        return area, 0.0, 0.0
    aspect = float(long_side / short_side)
    perimeter = _cv2.arcLength(biggest, True)
    circularity = float(4 * np.pi * _cv2.contourArea(biggest) / (perimeter * perimeter)) if perimeter > 1e-6 else 0.0
    return area, aspect, circularity


def _slot_score(hwnd, region, tpl_path) -> float:
    """格子与指定模板的匹配分（模板按原始像素，不缩放不旋转，四周补边容忍 1~4px 错位）。

    游戏里物品图标是固定尺寸、固定倾角（卡片一直是斜着放的），模板本身就是照着这个外观截的，
    所以直接原尺寸滑窗即可；缩放模板反而会让分数从 0.99 掉到 0.86。
    """
    gray = grab_region_gray(hwnd, region)
    template = _load_gray_template(tpl_path)
    if template is None:
        log(f"状态模板缺失：{tpl_path}", color="red")
        return -1.0
    padded = _cv2.copyMakeBorder(gray, SLOT_MATCH_PAD, SLOT_MATCH_PAD, SLOT_MATCH_PAD, SLOT_MATCH_PAD,
                                 _cv2.BORDER_REPLICATE)
    if template.shape[0] > padded.shape[0] or template.shape[1] > padded.shape[1]:
        log(f"格子区域小于模板，无法匹配：{tpl_path}", color="red")
        return -1.0
    return float(_cv2.matchTemplate(padded, template, _cv2.TM_CCOEFF_NORMED).max())


def _junk_reason(hwnd, region):
    """判断格子是否是垃圾卡；是则返回判定依据文本，否则返回 None。

    两种判定：模板分达标（普通卡/银卡任一 >= 0.70，实测真卡片 0.99、宝石 <=0.50）；
    或模板分落在 0.50~0.70 且形状像卡片（卡片是细长斜矩形，宝石/药水等圆形图标形状不同）。
    """
    silver = _slot_score(hwnd, region, SILVER_CARD_TPL_PATH)
    normal = _slot_score(hwnd, region, NORMAL_CARD_TPL_PATH)
    best = max(silver, normal)
    if best >= CARD_MATCH_THRESHOLD:
        kind = "银卡" if silver >= normal else "普通卡"
        return f"{kind}(模板分 {best:.2f})"
    if best >= CARD_GRAY_SCORE:
        rgb = grab_region_rgb(hwnd, region)
        area, aspect, circularity = _slot_blob_shape(rgb)
        if aspect >= CARD_SHAPE_ASPECT and circularity <= CARD_SHAPE_CIRCULARITY:
            return (f"形状兜底(模板分 {best:.2f} 偏低，长宽比 {aspect:.2f}≥{CARD_SHAPE_ASPECT}、"
                    f"圆度 {circularity:.2f}≤{CARD_SHAPE_CIRCULARITY})")
    return None


def _is_junk_slot(hwnd, region) -> bool:
    """格子内容与银卡或普卡模板任一匹配达标（或形状兜底成立），即认定为垃圾卡。"""
    return _junk_reason(hwnd, region) is not None


def _is_empty_slot(hwnd, region) -> bool:
    """格子内容与空槽模板匹配达标，即认定已丢弃成功。"""
    score = _slot_score(hwnd, region, NOTHING_TPL_PATH)
    return score >= NOTHING_MATCH_THRESHOLD


def _discard_slot(hwnd, region, drop_point) -> None:
    """丢弃单个格子：单击格子中心点，再到指定落点点击一次完成丢弃。

    :param drop_point: 本次使用的丢弃落点（窗口相对坐标）；地图滚动后固定落点可能落在
        墙壁/遮挡物上，失败时调用方会换一个落点重试
    """
    rect = get_window_rect(hwnd)
    slot_x, slot_y = _slot_center(region)
    slot_abs_x, slot_abs_y = to_absolute(rect, (slot_x, slot_y))
    # 单击垃圾格子
    pyautogui.moveTo(slot_abs_x, slot_abs_y)
    time.sleep(SLOT_CLICK_DELAY)
    pyautogui.click(slot_abs_x, slot_abs_y)
    time.sleep(SLOT_CLICK_DELAY)
    # 移动到丢弃落点，停留后再次点击完成丢弃
    drop_abs_x, drop_abs_y = to_absolute(rect, drop_point)
    pyautogui.moveTo(drop_abs_x, drop_abs_y)
    time.sleep(DROP_POINT_DELAY)
    pyautogui.click(drop_abs_x, drop_abs_y)
    # 落地/界面刷新需要一点时间，留足再回去校验，避免读到「已拿起」的残影
    time.sleep(DROP_SETTLE_DELAY)


def _open_bag(hwnd) -> None:
    """前置窗口并按 Ctrl+E 打开背包，等待界面刷新。"""
    activate_window(hwnd)
    time.sleep(0.5)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def _close_bag(hwnd) -> None:
    """前置窗口并按 Ctrl+E 关闭背包，等待界面刷新。"""
    activate_window(hwnd)
    time.sleep(0.5)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def _bag_looks_open(hwnd) -> bool:
    """确认背包界面确实已显示：看格子背景是不是背包的米黄底色。

    曾经用「某一格能匹配空槽或垃圾卡模板」判断，但整页被水晶、魔石塞满时既没有卡也没有空槽，
    会把已经打开的背包误判成没打开（于是反复关包重开）。改成看背景色后与页内内容无关：
    实测背包打开 20/20 格是米黄底，背包关闭时这片区域是场景画面，0/20。
    """
    panel_rgb = grab_region_rgb(hwnd, BAG_PANEL_REGION)
    cream_slots = 0
    total = len(BAG_SLOT_NAMES)
    for index, slot_name in enumerate(BAG_SLOT_NAMES, start=1):
        cream, _ = _slot_color_stats(panel_rgb, getattr(rectangles, slot_name))
        if cream >= BAG_SLOT_CREAM_RATIO:
            cream_slots += 1
            if cream_slots >= BAG_OPEN_SLOT_COUNT:
                return True
        if cream_slots + (total - index) < BAG_OPEN_SLOT_COUNT:
            return False
    return cream_slots >= BAG_OPEN_SLOT_COUNT


def _page_full_of_other_items(hwnd) -> bool:
    """当前背包页是否 20 格都被非卡片物品（水晶、魔石等）占满：没有空格、也没有可丢的卡。

    这种页面上既没有卡片也没有空槽，不能据此认定背包没打开；应当翻到下一页继续找卡。
    """
    panel_rgb = grab_region_rgb(hwnd, BAG_PANEL_REGION)
    for slot_name in BAG_SLOT_NAMES:
        cream, content = _slot_color_stats(panel_rgb, getattr(rectangles, slot_name))
        if cream < BAG_SLOT_CREAM_RATIO:
            return False
        if content < SLOT_CONTENT_RATIO:
            return False
    return True


def _drop_junk_card(hwnd, region, label, name, index, page_label) -> str:
    """丢弃一格垃圾卡并在失败时换落点重试。

    :return: "success"（已掉出/已空槽）、"gone"（该格已不是垃圾卡，视为处理完毕）、
        "failed"（多次尝试后仍是垃圾卡）
    """
    for attempt in range(1, DROP_SLOT_MAX_ATTEMPTS + 1):
        drop_point = DROP_POINT if attempt == 1 else DROP_POINT_FALLBACKS[(attempt - 2) % len(DROP_POINT_FALLBACKS)]
        if attempt > 1:
            log(f"[{label}] {name} {page_label}第{index}格未丢成功，换落点 {drop_point} 第{attempt}次尝试",
                color="yellow")
        _discard_slot(hwnd, region, drop_point)
        if _discard_event.is_set():
            return "failed"
        # 丢弃后校验：空了算成功；已不是垃圾卡（物品挪位占走该格）也算处理完
        if _is_empty_slot(hwnd, region):
            return "success"
        if not _is_junk_slot(hwnd, region):
            return "gone"
    return "failed"


def _discard_bag_slots(hwnd, label, name, page_label) -> tuple[int, int]:
    """逐格识别并丢弃当前背包页里的垃圾卡（普通卡与银卡都丢）。

    丢完一张卡后，后面格子里的物品可能往前挪位，从前往后扫一遍容易漏掉挪到已扫过的格子里的卡，
    因此一遍扫完仍识别到垃圾卡时会再复扫，直到某一遍完全识别不到垃圾卡为止。

    :param page_label: 日志里标识当前页（如「第一页」「第二页」）
    :return: (识别为垃圾卡的格数, 丢弃成功的格数)
    """
    junk_count = 0
    success_count = 0
    # 本轮多次尝试仍丢不掉的格子（格名 -> 格号）：复扫时不再重复折腾，留到下轮再试
    unresolved: dict[str, int] = {}
    for pass_index in range(1, BAG_SCAN_MAX_PASSES + 1):
        pass_junk = 0
        pass_success = 0
        for index, slot_name in enumerate(BAG_SLOT_NAMES, start=1):
            if _discard_event.is_set():
                return junk_count + pass_junk, success_count + pass_success
            if slot_name in unresolved:
                continue
            region = getattr(rectangles, slot_name)
            reason = _junk_reason(hwnd, region)
            if reason is None:
                continue
            pass_junk += 1
            log(f"[{label}] {name} {page_label}第{index}格识别为垃圾卡（{reason}），准备丢弃", color="yellow")
            result = _drop_junk_card(hwnd, region, label, name, index, page_label)
            if result == "success":
                pass_success += 1
                log(f"[{label}] {name} {page_label}第{index}格丢弃成功", color="green")
            elif result == "gone":
                pass_success += 1
                log(f"[{label}] {name} {page_label}第{index}格已无垃圾卡（物品挪位），跳过", color="white")
            else:
                unresolved[slot_name] = index
                log(f"[{label}] {name} {page_label}第{index}格尝试 {DROP_SLOT_MAX_ATTEMPTS} 次仍未丢出，留到下轮再试",
                    color="red")
        junk_count += pass_junk
        success_count += pass_success
        # 这一遍没有新的垃圾卡：本页已清干净，结束
        if pass_junk == 0:
            break
        if pass_index < BAG_SCAN_MAX_PASSES:
            log(f"[{label}] {name} {page_label}第{pass_index}遍扫完仍识别到 {pass_junk} 格垃圾卡，复扫一遍确认无遗漏",
                color="white")
    if unresolved:
        slots_desc = "、".join(f"第{index}格" for index in sorted(unresolved.values()))
        log(f"[{label}] {name} {page_label}本轮有 {len(unresolved)} 格未丢出（{slots_desc}），下轮丢卡会再尝试",
            color="red")
    return junk_count, success_count


def _flip_bag_pages(hwnd, label, name) -> None:
    """背包翻页：点击下一页 -> 点击第一页 -> 再次点击下一页，最终停留在第二页。

    三步走是为了让背包先刷到第二页、再刷回第一页、最后再回到第二页，
    确保第二页格子内容已完整刷新，便于随后在该页做一次丢卡。
    """
    rect = get_window_rect(hwnd)
    steps = (
        ("翻到下一页", BAG_PAGE_NEXT_POINT),
        ("翻回第一页", BAG_PAGE_FIRST_POINT),
        ("再翻到下一页", BAG_PAGE_NEXT_POINT),
    )
    for step_desc, point in steps:
        abs_x, abs_y = to_absolute(rect, point)
        log(f"[{label}] {name} 背包翻页：{step_desc} ({point[0]}, {point[1]})", color="white")
        _click(abs_x, abs_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)


def _discard_for_window(hwnd, label, name, with_page_turn: bool = False) -> None:
    """对单个窗口执行一轮开包丢卡：等回 waiting -> /0 回车 -> 开包 -> 逐格识别丢弃。

    :param with_page_turn: 为 True 时，第一页丢卡结束、关闭背包之前，先做一次背包翻页
        （下一页 -> 第一页 -> 下一页），并在停留的第二页再执行一次丢卡，最后关闭背包。
    """
    if hwnd is None:
        return
    log(f"[{label}] {name} 开始一轮丢卡检查", color="green")
    activate_window(hwnd)
    time.sleep(1)

    # 1) 等待战斗结束回到等待画面
    wait_for_stage(hwnd, (STAGE_WAITING,), _discard_event, DISCARD_WAIT_TIMEOUT)
    if _discard_event.is_set():
        return

    # 2) 已在等待画面，键盘输入 /0 回车
    log(f"[{label}] {name} 输入 /0 回车", color="white")
    pyautogui.typewrite("/0", interval=0.3)
    time.sleep(0.3)
    pyautogui.press("enter")
    time.sleep(1)

    # 3) Ctrl+E 打开背包，并确认背包界面真的显示出来了
    _open_bag(hwnd)
    retry = 0
    while not _bag_looks_open(hwnd) and retry < BAG_OPEN_RETRY:
        retry += 1
        log(f"[{label}] {name} 背包未打开（没匹配到背包界面，Ctrl+E 可能没生效），第{retry}次重新打开",
            color="yellow")
        # 先关一次再开，避免按键把本来就打开的背包又关掉
        _close_bag(hwnd)
        _open_bag(hwnd)
    if not _bag_looks_open(hwnd):
        log(f"[{label}] {name} 背包始终没显示出来，本轮跳过该窗口（请确认窗口未被遮挡）", color="red")
        return

    # 4) 先确认背包停在第一页：上一轮翻页丢卡结束时背包停在第二页，若游戏记住了页号，
    #    这一轮就会一直扫第二页、漏掉第一页的卡；点一次第一页按钮保证从第一页开始
    rect = get_window_rect(hwnd)
    first_page_x, first_page_y = to_absolute(rect, BAG_PAGE_FIRST_POINT)
    log(f"[{label}] {name} 背包确认回到第一页 ({BAG_PAGE_FIRST_POINT[0]}, {BAG_PAGE_FIRST_POINT[1]})", color="white")
    _click(first_page_x, first_page_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)

    # 5) 第一页逐格识别并丢弃
    junk_count, success_count = _discard_bag_slots(hwnd, label, name, "第一页")

    # 5b) 第一页整页都是水晶/魔石这类非卡片物品（既没卡也没空槽）时，翻到第二页去找卡。
    #     这种页面上「识别 0 格」不代表背包没开或已清干净，只是这一页确实没有可丢的卡
    page2_scanned = False
    if junk_count == 0 and not _discard_event.is_set() and _page_full_of_other_items(hwnd):
        log(f"[{label}] {name} 第一页 20 格全被水晶/魔石等物品占满（无卡片、无空槽），翻到第二页继续检查",
            color="white")
        next_x, next_y = to_absolute(get_window_rect(hwnd), BAG_PAGE_NEXT_POINT)
        _click(next_x, next_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)
        page2_scanned = True
        page2_junk, page2_success = _discard_bag_slots(hwnd, label, name, "第二页")
        junk_count += page2_junk
        success_count += page2_success
        if page2_junk == 0:
            if _page_full_of_other_items(hwnd):
                log(f"[{label}] {name} 第二页 20 格也全是非卡片物品（水晶/魔石等），没有可丢的卡",
                    color="white")
            else:
                log(f"[{label}] {name} 第二页没有可丢的卡", color="white")

    # 6) 需要额外翻页丢卡时：关闭背包前先翻到第二页再丢一次（前面已为整页无卡翻过页就不再重复）
    if with_page_turn and not page2_scanned and not _discard_event.is_set():
        _flip_bag_pages(hwnd, label, name)
        if not _discard_event.is_set():
            page2_junk, page2_success = _discard_bag_slots(hwnd, label, name, "第二页")
            junk_count += page2_junk
            success_count += page2_success

    # 7) 全部卡片处理完毕，Ctrl+E 关闭背包；关完再确认一次，避免背包留在打开状态挡住宿挂点击
    _close_bag(hwnd)
    close_retry = 0
    while _bag_looks_open(hwnd) and close_retry < BAG_OPEN_RETRY:
        close_retry += 1
        log(f"[{label}] {name} 关闭后背包仍在显示，第{close_retry}次重新关闭", color="yellow")
        _close_bag(hwnd)

    log(f"[{label}] {name} 本轮丢卡结束：识别垃圾 {junk_count} 格，成功丢弃 {success_count} 格", color="green")


# 各角色最近一次成功读取的魔力值（角色名 -> 当前魔法值），用于本次读取失败时兜底判断
_last_mp_values: dict[str, int] = {}


def _remember_mp(name, cur_mp: int) -> None:
    """记录角色最近一次成功读取的魔力值，供后续魔力读取失败时兜底。"""
    _last_mp_values[name] = cur_mp


def _read_mp_with_fallback(name, hwnd, label) -> int | None:
    """读取角色当前魔力；读取失败时用上次成功读取的魔力值兜底。

    :return: 当前魔力值；读取失败且从未成功读取过该角色魔力时返回 None。
    """
    cur_hp, max_hp, cur_mp, max_mp = read_hp_mp(hwnd)
    if max_mp > 0:
        _remember_mp(name, cur_mp)
        log(f"[{label}] {name} 当前魔力 {cur_mp}/{max_mp}", color="white")
        return cur_mp

    last_mp = _last_mp_values.get(name)
    if last_mp is None:
        log(f"[{label}] {name} 魔力读取失败且无历史魔力值可用，本次不做额外丢卡", color="yellow")
        return None
    log(f"[{label}] {name} 魔力读取失败，沿用上次读取的魔力 {last_mp} 兜底判断", color="yellow")
    return last_mp


def _all_mp_low(threshold: int = MP_LOW_THRESHOLD) -> bool:
    """判定全部角色的魔力是否都小于 threshold（本脚本两组双开即 4 个角色）。

    单个角色魔力读取失败（最大魔法识别为 0，说明 HUD 尚未刷新）时，用该角色上次成功读取的
    魔力值兜底，避免一直判不出结果而始终不做额外丢卡；从未成功读取过该角色魔力、或窗口缺失时
    仍返回 False，不做额外丢卡。
    """
    readings = []
    for team in _teams:
        for name, hwnd in (
            (team.primary_name, team.primary_hwnd),
            (team.secondary_name, team.secondary_hwnd),
        ):
            if hwnd is None:
                log(f"[{team.label}] {name} 窗口缺失，无法判定魔力，本次不做额外丢卡", color="yellow")
                return False
            cur_mp = _read_mp_with_fallback(name, hwnd, team.label)
            if cur_mp is None:
                return False
            readings.append((team.label, name, cur_mp))

    # 角色数按实际配置计算（当前两组 = 4 个角色），数量不足说明有窗口没读到，不做额外丢卡
    expected = len(_teams) * 2
    if len(readings) != expected:
        log(f"魔力判定角色数不足：{len(readings)}/{expected}，本次不做额外丢卡", color="yellow")
        return False

    all_low = all(cur_mp < threshold for _, _, cur_mp in readings)
    if all_low:
        log("全部 {} 个角色魔力均小于 {}：".format(expected, threshold)
            + "、".join(f"{label}-{name} {cur_mp}" for label, name, cur_mp in readings),
            color="yellow")
    else:
        log(f"存在魔力不小于 {threshold} 的角色，按常规丢卡执行", color="white")
    return all_low


def _discard_all_windows(with_page_turn: bool = False) -> None:
    """串行对全部队伍的窗口各执行一轮丢卡；缺失窗口自动跳过。

    :param with_page_turn: 透传给 _discard_for_window，为 True 时每窗口额外翻到第二页再丢一次
    """
    for team in _teams:
        if _discard_event.is_set():
            return
        if team.primary_hwnd is not None:
            _discard_for_window(team.primary_hwnd, team.label, team.primary_name, with_page_turn)
        if _discard_event.is_set():
            return
        if team.secondary_hwnd is not None:
            _discard_for_window(team.secondary_hwnd, team.label, team.secondary_name, with_page_turn)


def discard_round() -> None:
    """丢卡轮次：先挂起全部挂机线程，串行处理各窗口，结束后恢复挂机；缺失窗口自动跳过。

    开始丢卡时先判定 4 个角色的魔力：全部小于 MP_LOW_THRESHOLD 时，本轮改为执行翻页丢卡
    （第一页丢卡后翻到第二页再丢一次）；翻页丢卡已经包含两页的丢弃，本轮到此结束，
    不再追加一次常规丢卡轮。魔力不满足条件时按常规丢卡轮执行。
    """
    if _discard_event.is_set():
        return
    _suspend_event.set()
    log("丢卡开始，已暂停挂机", color="yellow")
    try:
        # 4 个角色魔力都小于阈值：本轮只做翻页丢卡（已含两页丢弃），不再追加常规丢卡
        if _all_mp_low():
            log(f"全部角色魔力均小于 {MP_LOW_THRESHOLD}，本轮执行翻页丢卡，不再重复常规丢卡", color="yellow")
            _discard_all_windows(with_page_turn=True)
        else:
            _discard_all_windows()
    finally:
        _suspend_event.clear()
        log("丢卡结束，恢复挂机", color="green")


def _run_discard_scheduler() -> None:
    """后台调度线程：脚本启动 DROP_FIRST_INTERVAL 秒后才开始跑调度，之后按 DROP_INTERVAL 周期触发。

    首次延迟期间不执行 schedule.run_pending，因此第一轮丢卡发生在启动约 10 分钟后；
    schedule 任务本身仍按 DROP_INTERVAL 注册，门控打开时任务已到期会立刻执行一次，
    随后恢复每 DROP_INTERVAL 秒一轮的节奏。
    """
    start = time.time()
    while not _discard_event.is_set() and time.time() - start < DROP_FIRST_INTERVAL:
        time.sleep(POLL_INTERVAL)

    while not _discard_event.is_set():
        schedule.run_pending()
        time.sleep(POLL_INTERVAL)


# 已启动的队伍列表
_teams: list[Team] = []

# 丢卡定时器与调度线程
_discard_event = threading.Event()
# 挂机挂起信号：置位时各挂机线程暂停动作，丢卡轮次结束后清除恢复
_suspend_event = threading.Event()
_discard_scheduler_thread: threading.Thread | None = None
_discard_job = None


def stop_all() -> None:
    """停止全部队伍与丢卡定时器。"""
    global _discard_job, _discard_scheduler_thread
    _discard_event.set()
    _suspend_event.clear()
    schedule.clear()
    _discard_job = None
    _discard_scheduler_thread = None
    for team in _teams:
        team.stop()


def main():
    """按 TEAMS 配置逐组查找窗口；窗口齐全且预检通过的组启动挂机，缺窗口/预检失败的组跳过，互不影响。"""
    print("==============脚本开始=================", flush=True)
    global _teams
    global _discard_job, _discard_scheduler_thread
    _teams = []
    # 新一轮运行从零开始记录魔力兜底值，避免沿用上次运行的旧数据
    _last_mp_values.clear()

    for cfg in TEAMS:
        team = Team(cfg["label"], cfg["primary"], cfg["secondary"])
        primary_hwnd, secondary_hwnd = team.find_windows()

        missing = [
            name for name, hwnd in (
                (team.primary_name, primary_hwnd),
                (team.secondary_name, secondary_hwnd),
            ) if hwnd is None
        ]
        if missing:
            log(f"[{team.label}] 未找到窗口：" + "、".join(missing) + "，本组跳过", color="red")
            notifier.warn(f"窗口缺失（{team.label}）", "未找到：" + "、".join(missing))
            continue

        activate_window(primary_hwnd)
        time.sleep(1)

        # 若小地图未打开则先按 Ctrl+S 打开，打开后重新判定
        if not ensure_minimap_open(primary_hwnd):
            log(f"[{team.label}] 小地图未能打开，本组跳过", color="red")
            continue

        # 获得小地图中当前主要人物的坐标
        loc = get_location(primary_hwnd)
        if loc is None:
            log(f"[{team.label}] 未能读取主人物坐标，请确认游戏坐标 HUD 已显示后重试，本组跳过", color="red")
            continue
        east, south = loc
        log(f"[{team.label}] 小地图中主人物坐标：东 {east}  南 {south}", color="green")

        # 启动本组后台挂机循环：等待画面随机遇敌 -> 战斗 -> 结算 -> 归位判断
        team.start()
        _teams.append(team)
        log(f"[{team.label}] 挂机脚本已启动", color="green")

    if not _teams:
        log("没有可运行的队伍，脚本退出", color="red")
        return None

    # 启动丢卡定时调度：首次在 DROP_FIRST_INTERVAL 秒后，之后每 DROP_INTERVAL 秒串行对各窗口开包丢垃圾卡
    _discard_event.clear()
    _suspend_event.clear()
    schedule.clear()
    _discard_job = schedule.every(DROP_INTERVAL).seconds.do(discard_round)
    _discard_scheduler_thread = threading.Thread(target=_run_discard_scheduler, daemon=True)
    _discard_scheduler_thread.start()
    log(f"丢卡定时器已启动，首次在 {DROP_FIRST_INTERVAL} 秒后执行，之后每 {DROP_INTERVAL} 秒执行一轮", color="green")

    return _teams


if __name__ == "__main__":
    main()
    # 主线程阻塞保持挂机运行；任一组线程结束或收到 Ctrl+C 时停止全部队伍
    try:
        while any(team.thread is not None and team.thread.is_alive() for team in _teams):
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        stop_all()
    log("挂机脚本已停止", color="yellow")
