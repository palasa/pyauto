"""挂机遇敌脚本（单窗口），支持两种走动模式。

模式一·中心点模式（默认）：以指定坐标为中心点，在 center ± range 范围内随机点击遇敌，
偏离范围后按坐标偏差走回中心点。

模式二·路线模式：给定 2~4 个坐标点，按 A->B->C->A（或 A->B->C->D->A）的顺序循环走动：
朝当前目标点逐格走位，走到就切到下一个点；走动途中触发的战斗照常处理，
战斗结束回到等待画面后继续朝当前目标点走。

不包含（这些仍留在 money_kannabela.py 里）：
    多组并行挂机、场景操作锁、定时开包丢卡、被系统传送后的回坎村走位、小地图坐标 HUD 之外的功能。

用法::

    python auto_walk_fight.py 申留真                      # 传窗口标题关键字（一般是角色名）
    python auto_walk_fight.py 申留真 --center 20 31 --range 4
    python auto_walk_fight.py 申留真 --mode route --route 20,31 25,31 30,35
    python auto_walk_fight.py                            # 不传时用脚本里的 WINDOW_NAME 常量

Ctrl+C 停止脚本（会正常退出，不留后台线程）。
"""

import argparse
import os
import random
import threading
import time
from typing import Any

import cv2
import numpy as np
import pyautogui

import coodinates
import rectangles
from digit_match import grab_region_gray
from get_hp_mp_coordinate import get_location, read_hp_mp, read_location
from log_utils import log
from window_utils import (
    activate_window,
    find_first_window,
    get_window_rect,
    grab_region_rgb,
    point_belongs_to_window,
    to_absolute,
)

# cv2 为二进制扩展，类型存根不完整，静态分析易误报；别名标注为 Any 后按实际运行处理
_cv2: Any = cv2

# ============ 遇敌中心点与走动范围 ============
# 遇敌中心点坐标（小地图的东 / 南坐标）
CENTER_POSITION = (20, 31)
# 允许人物随机走动的范围：与中心点任一坐标差值不超过该值，
# 例：中心点 (20, 31)、范围 4，则人物只应待在 东 16~24 且 南 27~35 内，超出就走回中心点
RANDOM_MOVE_SIZE = 4

# ============ 走动模式 ============
# 中心点模式：在 CENTER_POSITION ± RANDOM_MOVE_SIZE 里随机走位（原有逻辑）
MODE_CENTER = "center"
# 路线模式：在 ROUTE_POINTS 之间按 A->B->C->…->A 循环走动
MODE_ROUTE = "route"
# 当前走动模式（界面 / 命令行启动时由 prepare_window 设置）
WALK_MODE = MODE_CENTER
# 路线模式的坐标点（东, 南），按顺序循环，至少 2 个
ROUTE_POINTS: tuple = ()
# 当前正走向的路线点下标（模块级，主循环与界面共用一个值）
route_index = 0
# 到达判定容差：两个方向的偏差都不超过该值就算到点（走位按格点击，可能差 1 格）
ROUTE_REACH_TOLERANCE = 1
# 一次朝目标点走位的步数上限，避免被障碍卡住时死循环
ROUTE_MAX_STEPS = 40

# 不传命令行参数时默认使用的窗口标题关键字（一般是角色名）
WINDOW_NAME = ""

# 等待画面血蓝安全值：当前生命或魔法低于该值即停止脚本
HP_SAFE_VALUE = 200
MP_SAFE_VALUE = 100

# 小地图标题栏模板路径与打开判定相似度下限（CCOEFF_NORMED，越大越相似）
MINIMAP_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "minimap.png")
# 滑动匹配取最佳分后，达到该相似度即视为小地图已打开（实测打开约 0.74，关闭约 0.25）
MINIMAP_MATCH_THRESHOLD = 0.55
# 小地图未打开时按 Ctrl+S 的重试次数与每次等待刷新秒数
MINIMAP_OPEN_RETRY = 3
OPEN_MAP_DELAY = 1.5

# 等待画面 / 战斗画面模板路径
WAITING_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "waiting.png")
BATTLE_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "battle.png")
# 战斗画面模板匹配相似度下限
STAGE_MATCH_THRESHOLD = 0.60
# 等待画面模板匹配相似度下限：实测等待帧离线 1.000、实时 0.703；关闭/结算帧 ≤0.219
WAITING_MATCH_THRESHOLD = 0.50
# 模板匹配允许的横向/纵向错位容差（像素），吸收窗口边框导致的 1~2px 偏移
STAGE_MATCH_PAD = 2

# 结算画面判定：截取弹窗标题条横带，统计米黄色像素占比，占比达标即认定为结算画面（排他）
SETTLEMENT_CREAM_RATIO = 0.15
# 米黄底色规则：高 R、次高 G、B 明显偏低，且 R-B 差值大于阈值
CREAM_MIN_R = 200
CREAM_MIN_G = 185
CREAM_MAX_B = 200
CREAM_MIN_RB_DIFF = 25

# 状态轮询间隔（秒）
POLL_INTERVAL = 1.0
# 结算画面点击中心点后等待回到等待画面的超时（秒）
SETTLEMENT_WAIT_TIMEOUT = 3.0
# 点击遇敌后等待进入战斗的超时（秒）：超时仍留在等待画面则下一轮重新点击
ENCOUNTER_WAIT_TIMEOUT = 6.0
# 战斗画面最长等待结算的秒数（超时仍未出结算则记日志，继续下一轮判定）
BATTLE_WAIT_TIMEOUT = 120.0
# 归位走位的最大步数，避免方向异常时死循环
WALK_MAX_STEPS = 8

# 挂机状态枚举（字符串标识）
STAGE_WAITING = "waiting"        # 等待画面
STAGE_BATTLE = "battle"          # 战斗画面
STAGE_SETTLEMENT = "settlement"  # 结算画面
STAGE_UNKNOWN = "unknown"        # 三态均未匹配

# 画面阶段对应的界面文案（状态栏显示用）
STAGE_LABELS = {
    STAGE_WAITING: "等待中",
    STAGE_BATTLE: "战斗中",
    STAGE_SETTLEMENT: "结算中",
}

# 当前画面阶段：主循环（含 wait_for_stage / 走位）随时更新，界面线程每秒读取显示
current_stage = STAGE_UNKNOWN

# 各状态模板灰度图缓存：路径 -> 原始灰度图（同一进程内只读共享）
_template_cache: dict[str, Any] = {}

# 已战斗次数：本次运行中检测到进入战斗画面的次数（界面轮询显示用）
battle_count = 0


class SetupError(Exception):
    """启动前的准备环节失败（找不到窗口、小地图打不开、读不到坐标等）。

    异常消息直接就是给用户看的原因，界面层可以原样显示。
    """


def reset_battle_count() -> None:
    """把已战斗次数清零（界面每次点「开始执行」时调用）。"""
    global battle_count
    battle_count = 0


def reset_route_index() -> None:
    """把路线点下标复位到第一个点（界面每次点「开始执行」时调用）。"""
    global route_index
    route_index = 0


def current_route_target():
    """返回当前要走向的路线点 (东, 南)；没配置路线点时返回 None。"""
    if not ROUTE_POINTS:
        return None
    return ROUTE_POINTS[route_index % len(ROUTE_POINTS)]


def _set_current_stage(stage) -> None:
    """记录当前画面阶段（只在后台线程里写）。"""
    global current_stage
    current_stage = stage


def reset_current_stage() -> None:
    """把当前画面阶段复位（界面每次点「开始执行」时调用）。"""
    _set_current_stage(STAGE_UNKNOWN)


def get_stage_label() -> str:
    """返回状态栏要显示的阶段文案；还没判定出具体阶段时按「等待中」显示。"""
    return STAGE_LABELS.get(current_stage, STAGE_LABELS[STAGE_WAITING])


def _count_battle() -> None:
    """检测到进入战斗画面时累加已战斗次数。"""
    global battle_count
    battle_count += 1


# ============ 基础动作 ============

def _click(x, y, move_delay: float = 0.5, click_delay: float = 1.0):
    """在指定绝对坐标点击。

    不启动鼠标回弹锁定线程：点击前后不把光标拉回固定位置，用户可自由操作鼠标。
    move_delay 为移动到目标点后的停留秒数，click_delay 为点击后的停留秒数（均允许小数）。
    """
    pyautogui.moveTo(x, y)
    time.sleep(move_delay)
    pyautogui.click(x, y)
    time.sleep(click_delay)


# ============ 三态画面判定 ============

def _click_on_window(hwnd, abs_x, abs_y, label, desc) -> bool:
    """确认落点真的属于游戏窗口后再点击，避免窗口被别的程序盖住时点到别人身上。

    :return: True 表示已点击；False 表示落点不在该窗口，本次跳过（调用方决定是否重试）
    """
    if not point_belongs_to_window(hwnd, abs_x, abs_y):
        log(f"[{label}] {desc} 的落点不在游戏窗口上（窗口可能被遮挡），本次跳过点击", color="yellow")
        return False
    _click(abs_x, abs_y)
    return True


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
        # 先点一下场景内地面（原脚本的做法：确保窗口拿到输入焦点），落点必须是游戏窗口才点
        rect = get_window_rect(hwnd)
        if not _click_on_window(hwnd, rect[0] + 320, rect[1] + 266, "小地图", "点击脚下"):
            log("游戏窗口被别的程序盖住，点不到游戏画面，稍后重试", color="yellow")
            time.sleep(POLL_INTERVAL)
            continue
        time.sleep(1)
        # Ctrl+S 是键盘事件，必须发给游戏窗口：前台切不过去就不按，避免按到别的程序
        if not activate_window(hwnd):
            log("游戏窗口没能切到前台，本轮不按 Ctrl+S（避免按键发到别的窗口），稍后重试", color="yellow")
            time.sleep(POLL_INTERVAL)
            continue
        pyautogui.hotkey("ctrl", "s", interval=0.3)
        time.sleep(OPEN_MAP_DELAY)
        if is_minimap_open(hwnd):
            log("小地图已打开", color="green")
            return True

    log("多次尝试后小地图仍未打开", color="red")
    return False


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


def detect_stage(hwnd, update_state=True) -> str:
    """按优先级判定当前画面阶段，返回 STAGE_* 标识；三态均不匹配时返回 STAGE_UNKNOWN。

    判定顺序（前一级命中即短路返回，不再走后续判定）：
    1) 结算：标题条米黄占比达标即结算画面（排他，不可能是其他画面）；
    2) 战斗中：battle 模板匹配达标；
    3) 等待：waiting 模板匹配达标。

    命中的阶段会同步写入模块级 current_stage，界面线程据此显示「等待中/战斗中/结算中」；
    三态都没识别时不更新，避免画面切换瞬间状态栏来回闪。
    update_state=False 时只判定不写入（界面在表格里读别的窗口时用，避免把状态栏带偏）。
    """
    stage = STAGE_UNKNOWN
    if is_settlement(hwnd):
        stage = STAGE_SETTLEMENT
    elif is_battle(hwnd):
        stage = STAGE_BATTLE
    elif is_waiting(hwnd):
        stage = STAGE_WAITING
    if stage != STAGE_UNKNOWN and update_state:
        _set_current_stage(stage)
    return stage


def wait_for_stage(hwnd, target_stages, stop_event, timeout: float | None = None,
                   pause_event=None) -> str:
    """轮询直到进入目标阶段之一；超时、停止信号或暂停信号置位时返回最后一次判定的阶段。"""
    start = time.time()
    stage = detect_stage(hwnd)
    while not stop_event.is_set() and stage not in target_stages:
        # 暂停时尽快退出等待，把控制权交回主循环（主循环会停在暂停状态，不再发鼠标动作）
        if pause_event is not None and pause_event.is_set():
            break
        if timeout is not None and time.time() - start > timeout:
            break
        time.sleep(POLL_INTERVAL)
        stage = detect_stage(hwnd)
    return stage


def _wait_while_paused(pause_event, stop_event, label) -> bool:
    """暂停期间原地等待，不发任何鼠标动作；返回 False 表示等待中收到停止信号。"""
    if pause_event is None or not pause_event.is_set():
        return True
    log(f"[{label}] 脚本已暂停，等待继续", color="yellow")
    while pause_event.is_set():
        if stop_event.is_set():
            log(f"[{label}] 暂停期间收到停止信号，退出循环", color="yellow")
            return False
        time.sleep(POLL_INTERVAL)
    log(f"[{label}] 脚本已继续", color="green")
    return True


# ============ 中心点范围遇敌 ============

def random_walk_range():
    """根据中心点与范围计算允许走动区域，返回 ((最小东, 最小南), (最大东, 最大南))。"""
    cx, cy = CENTER_POSITION
    return (cx - RANDOM_MOVE_SIZE, cy - RANDOM_MOVE_SIZE), (cx + RANDOM_MOVE_SIZE, cy + RANDOM_MOVE_SIZE)


def is_out_of_center(east: int, south: int) -> bool:
    """判断当前坐标与中心点的差值是否超出 RANDOM_MOVE_SIZE 范围。"""
    cx, cy = CENTER_POSITION
    return abs(east - cx) > RANDOM_MOVE_SIZE or abs(south - cy) > RANDOM_MOVE_SIZE


def _random_region_point(region):
    """在给定相对矩形区域内随机取一个点，返回 (rel_x, rel_y)。"""
    rel_x = random.randint(region["left"], region["right"])
    rel_y = random.randint(region["top"], region["bottom"])
    return rel_x, rel_y


def click_random_encounter(hwnd, label) -> bool:
    """在 AUTO_FIGHT 区域内随机点击一个点，触发随机遇敌进入战斗。"""
    rect = get_window_rect(hwnd)
    rel_x, rel_y = _random_region_point(rectangles.AUTO_FIGHT)
    abs_x, abs_y = to_absolute(rect, (rel_x, rel_y))
    log(f"[{label}] 等待画面，点击场景 ({rel_x}, {rel_y}) 尝试遇敌", color="green")
    return _click_on_window(hwnd, abs_x, abs_y, label, "遇敌点击")


def _walk_step(hwnd, direction_point, label="") -> None:
    """在场景内点击指定方向格点走一步；direction_point 为 None 时跳过。"""
    if direction_point is None:
        return
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, direction_point)
    _click_on_window(hwnd, abs_x, abs_y, label, "走位点击")
    time.sleep(POLL_INTERVAL)


def _click_by_offset(hwnd, dx, dy, label) -> None:
    """按「还需要往东 dx 格、往南 dy 格」的偏差点击方向格点走一步。

    dx > 0 表示目标在东边、需要往东走，dx < 0 往西；dy > 0 往南、dy < 0 往北。
    偏差超过 4 格时先按 4 格走（场景里最远只能一次点 4 格）。
    """
    east_points = (coodinates.EAST_ONE, coodinates.EAST_TWO,
                   coodinates.EAST_THREE, coodinates.EAST_FOUR)
    west_points = (coodinates.WEST_ONE, coodinates.WEST_TWO,
                   coodinates.WEST_TRHEE, coodinates.WEST_FOUR)
    north_points = (coodinates.NORTH_ONE, coodinates.NORTH_TWO,
                    coodinates.NORTH_THREE, coodinates.NORTH_FOUR)
    south_points = (coodinates.SOUTH_ONE, coodinates.SOUTH_TWO,
                    coodinates.SOUTH_THREE, coodinates.SOUTH_FOUR)

    if dx > 0:      # 目标在东边，往东走
        _walk_step(hwnd, east_points[min(dx - 1, len(east_points) - 1)], label)
    elif dx < 0:    # 目标在西边，往西走
        _walk_step(hwnd, west_points[min(-dx - 1, len(west_points) - 1)], label)

    if dy > 0:      # 目标在南边，往南走
        _walk_step(hwnd, south_points[min(dy - 1, len(south_points) - 1)], label)
    elif dy < 0:    # 目标在北边，往北走
        _walk_step(hwnd, north_points[min(-dy - 1, len(north_points) - 1)], label)


def walk_back_to_center(hwnd, label, stop_event, pause_event=None) -> None:
    """偏离中心点范围后，按坐标偏差选择方向点击格点，逐步走回中心点附近。

    坐标只在等待画面读取：走一步后若已进入战斗/结算画面，则结束本次归位并交回主循环
    按阶段调度，不在战斗/结算界面读取坐标（该界面无坐标 HUD）。
    """
    cx, cy = CENTER_POSITION

    for _ in range(WALK_MAX_STEPS):
        if stop_event.is_set():
            return
        # 暂停：立刻停手，本次归位到此为止，恢复后由主循环重新判定
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次归位", color="white")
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
            _click_by_offset(hwnd, -dx, 0, label)
        elif dx < 0:  # 偏西，往东走
            _click_by_offset(hwnd, -dx, 0, label)

        if dy > 0:  # 偏南，往北走
            _click_by_offset(hwnd, 0, -dy, label)
        elif dy < 0:  # 偏北，往南走
            _click_by_offset(hwnd, 0, -dy, label)

    log(f"[{label}] 归位步数已达上限，请确认人物位置", color="yellow")


def walk_to_point(hwnd, target, label, stop_event, pause_event=None) -> str:
    """在当前等待画面里朝目标坐标走位，返回结果标识。

    每点一步就重读坐标：这一步可能已经遇敌进战斗，此时立刻收手交回主循环
    （战斗/结算画面没有坐标 HUD，不能在里面读坐标），战斗结束后再从当前位置接着走。

    :return: "arrived" 已到达；"left" 已离开等待画面；"failed" 坐标读不到；
             "paused" 被暂停；"stop" 收到停止；"limits" 步数达上限仍未到达
    """
    target_east, target_south = target

    for _ in range(ROUTE_MAX_STEPS):
        if stop_event.is_set():
            return "stop"
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次走位", color="white")
            return "paused"
        if detect_stage(hwnd) != STAGE_WAITING:
            log(f"[{label}] 已离开等待画面，暂停本次走位，交由主循环处理", color="white")
            return "left"
        loc = get_location(hwnd)
        if loc is None:
            log(f"[{label}] 坐标读取失败，暂停本次走位，下一轮再判断", color="yellow")
            return "failed"

        east, south = loc
        dx, dy = target_east - east, target_south - south
        if abs(dx) <= ROUTE_REACH_TOLERANCE and abs(dy) <= ROUTE_REACH_TOLERANCE:
            log(f"[{label}] 到达路线点：东 {east} 南 {south}"
                f"（目标 东 {target_east} 南 {target_south}）", color="green")
            return "arrived"

        log(f"[{label}] 当前坐标：东 {east} 南 {south}，目标 东 {target_east} 南 {target_south}，"
            f"偏差 东 {dx} 南 {dy}", color="green")
        _click_by_offset(hwnd, dx, dy, label)

    log(f"[{label}] 连续 {ROUTE_MAX_STEPS} 步仍未到达目标点，本轮先放弃", color="yellow")
    return "limits"


def route_walk_step(hwnd, label, stop_event, pause_event=None) -> None:
    """路线模式走一步：朝当前目标点走，走到了就把目标切到下一个点（循环）。

    路线点按 A->B->C->…->A 的顺序循环；走位被战斗打断（"left"）时不动下标，
    下次回到等待画面继续朝同一个点走；步数超限（"limits"）时切到下一个点，避免卡死在原地。
    """
    global route_index

    if not ROUTE_POINTS:
        log(f"[{label}] 路线模式没有配置坐标点，停止脚本", color="red")
        return

    target = ROUTE_POINTS[route_index % len(ROUTE_POINTS)]
    result = walk_to_point(hwnd, target, label, stop_event, pause_event)

    if result in ("arrived", "limits"):
        if result == "limits":
            log(f"[{label}] 没能走到 东 {target[0]} 南 {target[1]}，先切下一个路线点", color="yellow")
        route_index = (route_index + 1) % len(ROUTE_POINTS)
        next_target = ROUTE_POINTS[route_index]
        log(f"[{label}] 下一个路线点（{route_index + 1}/{len(ROUTE_POINTS)}）："
            f"东 {next_target[0]} 南 {next_target[1]}", color="green")


def check_hp_mp_safe(hwnd, label) -> bool:
    """读取窗口当前生命/魔法，低于安全值时返回 False，让调用方暂停脚本。

    安全值来自 HP_SAFE_VALUE / MP_SAFE_VALUE（界面或命令行可配），0 表示不检查该项。
    整屏血蓝均未识别（最大生命、最大魔法都为 0）视为 HUD 尚未刷新，本轮跳过、下一轮重读，
    不误判为低血低蓝。
    """
    cur_hp, max_hp, cur_mp, max_mp = read_hp_mp(hwnd, STAGE_WAITING)
    if max_hp == 0 and max_mp == 0:
        log(f"[{label}] 血蓝读取失败，本轮跳过，下一轮重读", color="yellow")
        return True
    log(f"[{label}] 生命 {cur_hp}/{max_hp} 魔法 {cur_mp}/{max_mp}", color="white")
    unsafe = []
    if HP_SAFE_VALUE > 0 and cur_hp < HP_SAFE_VALUE:
        unsafe.append(f"生命 {cur_hp}（安全值 {HP_SAFE_VALUE}）")
    if MP_SAFE_VALUE > 0 and cur_mp < MP_SAFE_VALUE:
        unsafe.append(f"魔法 {cur_mp}（安全值 {MP_SAFE_VALUE}）")
    if not unsafe:
        return True
    log(f"[{label}] 状态不足，需要暂停：" + "；".join(unsafe), color="red")
    return False


def fight_loop(hwnd, label, stop_event, pause_event=None) -> None:
    """按画面阶段调度 等待 -> 战斗 -> 结算 -> 等待；等待画面里先判中心点范围再点遇敌。

    pause_event 置位时进入暂停：停在两轮动作之间原地等待，不发出任何鼠标动作；
    界面层（auto_walk_fight_gui.py）用它实现「暂停/继续」。
    """
    last_stage = None
    while not stop_event.is_set():
        # 暂停：原地等待，恢复或收到停止信号后再继续
        if pause_event is not None and pause_event.is_set():
            if not _wait_while_paused(pause_event, stop_event, label):
                break
            continue

        stage = detect_stage(hwnd)
        # 一场战斗在「战斗画面 -> 结算画面」这一刻才算结束、记一次；
        # 刚进入战斗画面不计数（战斗可能是上一场遗留，且此时还没打完）
        if stage == STAGE_SETTLEMENT and last_stage == STAGE_BATTLE:
            _count_battle()
            log(f"[{label}] 战斗结束进入结算（已战斗 {battle_count} 次）", color="green")
        elif stage == STAGE_BATTLE and last_stage != STAGE_BATTLE:
            log(f"[{label}] 进入战斗，等待战斗结束", color="green")
        last_stage = stage
        log(f"[{label}] 当前画面阶段：{stage}")

        if stage == STAGE_WAITING:
            # 进入等待画面先校验血蓝：低于安全值就暂停（不停止脚本），处理完由「继续」恢复挂机
            if not check_hp_mp_safe(hwnd, label):
                if pause_event is None:
                    # 命令行直跑没有暂停通道，只能停下来
                    log(f"[{label}] 血魔低于安全值，脚本停止", color="red")
                    stop_event.set()
                    break
                log(f"[{label}] 血魔低于安全值，已暂停脚本，处理后点「继续」恢复", color="yellow")
                pause_event.set()
                continue
            if WALK_MODE == MODE_ROUTE:
                # 路线模式：朝当前路线点走位，走位本身就会触发随机遇敌
                route_walk_step(hwnd, label, stop_event, pause_event)
                continue
            # 结算回到等待后，先判断是否偏离中心点；偏离则归位，未偏离再随机点击遇敌
            loc = get_location(hwnd)
            if loc is None:
                log(f"[{label}] 坐标读取失败，本轮跳过，下一轮重读", color="yellow")
                continue
            east, south = loc
            log(f"[{label}] 当前坐标：东 {east} 南 {south}")
            if is_out_of_center(east, south):
                log(f"[{label}] 偏离中心点范围，开始走回中心点", color="green")
                walk_back_to_center(hwnd, label, stop_event, pause_event)
                continue
            # 在中心点范围内：点击场景随机点触发遇敌
            # 先尽力把窗口切到前台；切不过去也没关系——点击是按屏幕坐标发的，
            # 只要落点确实在游戏窗口上（_click_on_window 会校验）就能点中，并顺带把窗口激活
            if not activate_window(hwnd):
                log(f"[{label}] 游戏窗口没能切到前台，仍按落点校验尝试点击", color="yellow")
            if not click_random_encounter(hwnd, label):
                # 落点不在游戏窗口上（被别的程序盖住），本轮不等待，下一轮重新判定
                time.sleep(POLL_INTERVAL)
                continue
            # 点击后等待进入战斗（或直接出结算），避免重复点击；超时未进战则下一轮重点
            wait_for_stage(hwnd, (STAGE_BATTLE, STAGE_SETTLEMENT),
                           stop_event, ENCOUNTER_WAIT_TIMEOUT, pause_event)

        elif stage == STAGE_BATTLE:
            # 战斗画面不做操作，等待结算画面出现
            log(f"[{label}] 战斗中，等待结算画面", color="white")
            wait_for_stage(hwnd, (STAGE_SETTLEMENT, STAGE_WAITING),
                           stop_event, BATTLE_WAIT_TIMEOUT, pause_event)

        elif stage == STAGE_SETTLEMENT:
            # 结算画面：点击中心点立刻结束结算，等待回到等待画面
            log(f"[{label}] 进入结算画面，点击中心点快速跳过", color="green")
            rect = get_window_rect(hwnd)
            abs_x, abs_y = to_absolute(rect, coodinates.CENTER)
            _click_on_window(hwnd, abs_x, abs_y, label, "结算点击")
            wait_for_stage(hwnd, (STAGE_WAITING,), stop_event,
                           SETTLEMENT_WAIT_TIMEOUT, pause_event)

        else:
            # 三态均未识别，短暂等待后重新判定
            time.sleep(POLL_INTERVAL)


def prepare_window(window_keyword, center=None, move_range=None, hp_safe=None, mp_safe=None,
                   mode=None, route_points=None):
    """查找窗口、应用走动模式/坐标/安全血魔设置、确保小地图打开并读取起点坐标。

    :param window_keyword: 窗口标题关键字（一般是角色名）
    :param center: 中心点坐标 (东, 南)；None 表示沿用脚本里的 CENTER_POSITION（路线模式不用）
    :param move_range: 走动范围；None 表示沿用脚本里的 RANDOM_MOVE_SIZE（路线模式不用）
    :param hp_safe: 生命安全值；None 表示沿用脚本里的 HP_SAFE_VALUE，0 表示不检查
    :param mp_safe: 魔法安全值；None 表示沿用脚本里的 MP_SAFE_VALUE，0 表示不检查
    :param mode: 走动模式 MODE_CENTER / MODE_ROUTE；None 表示沿用脚本里的 WALK_MODE
    :param route_points: 路线模式的坐标点列表 [(东, 南), ...]，按顺序循环，至少 2 个
    :return: (hwnd, label)
    :raises SetupError: 任一环节失败，异常消息即给用户看的原因
    """
    global CENTER_POSITION, RANDOM_MOVE_SIZE, HP_SAFE_VALUE, MP_SAFE_VALUE
    global WALK_MODE, ROUTE_POINTS

    if mode is not None:
        mode = str(mode)
        if mode not in (MODE_CENTER, MODE_ROUTE):
            raise SetupError(f"未知的走动模式：{mode}")
        WALK_MODE = mode
    if route_points is not None:
        points = []
        for index, point in enumerate(route_points, start=1):
            try:
                points.append((int(point[0]), int(point[1])))
            except (TypeError, ValueError, IndexError):
                raise SetupError(f"第 {index} 个路线点格式不对：{point}（应为 (东, 南) 两个整数）")
        ROUTE_POINTS = tuple(points)
    if WALK_MODE == MODE_ROUTE and len(ROUTE_POINTS) < 2:
        raise SetupError("路线模式至少需要 2 个坐标点（例如 A、B）")
    if ROUTE_POINTS and len(set(ROUTE_POINTS)) != len(ROUTE_POINTS):
        raise SetupError(f"路线点不能重复（否则会在原地反复“到达”空转）：{ROUTE_POINTS}")
    reset_route_index()

    if center is not None:
        CENTER_POSITION = (int(center[0]), int(center[1]))
    if move_range is not None:
        move_range = int(move_range)
        if move_range < 0:
            raise SetupError("走动范围不能为负数")
        RANDOM_MOVE_SIZE = move_range
    if hp_safe is not None:
        hp_safe = int(hp_safe)
        if hp_safe < 0:
            raise SetupError("生命安全值不能为负数")
        HP_SAFE_VALUE = hp_safe
    if mp_safe is not None:
        mp_safe = int(mp_safe)
        if mp_safe < 0:
            raise SetupError("魔法安全值不能为负数")
        MP_SAFE_VALUE = mp_safe

    label = window_keyword
    hwnd = find_first_window(label)
    if hwnd is None:
        raise SetupError(f"未找到标题包含「{label}」的窗口，请确认游戏窗口已打开")

    activate_window(hwnd)
    time.sleep(1)

    # 小地图是读坐标的前提：没开就先按 Ctrl+S 打开
    if not ensure_minimap_open(hwnd):
        raise SetupError("小地图未能打开：请确认游戏窗口未被遮挡、能切到前台，且可正常按 Ctrl+S 呼出小地图")

    loc = get_location(hwnd)
    if loc is None:
        raise SetupError("未能读取人物坐标：请确认游戏坐标 HUD 已显示后重试")

    low, high = random_walk_range()
    if WALK_MODE == MODE_ROUTE:
        route_text = " → ".join(f"({e},{s})" for e, s in ROUTE_POINTS)
        log(f"[{label}] 走动模式：路线模式，路线循环 {route_text} → 回到第一个点", color="green")
    else:
        log(f"[{label}] 走动模式：中心点模式，遇敌中心点：东 {CENTER_POSITION[0]} 南 {CENTER_POSITION[1]}，"
            f"允许走动范围：东 {low[0]}~{high[0]} 南 {low[1]}~{high[1]}", color="green")
    log(f"[{label}] 安全血魔：生命 {HP_SAFE_VALUE}、魔法 {MP_SAFE_VALUE}"
        f"（0 表示不检查该项）", color="green")
    log(f"[{label}] 起点坐标：东 {loc[0]} 南 {loc[1]}", color="green")
    return hwnd, label


def _parse_route_point(text):
    """"20,31" / "20 31" / "20-31" 之类的写法解析成 (东, 南)；格式不对抛 ValueError。"""
    parts = [p for p in text.replace(",", " ").replace("，", " ").replace("-", " ").split() if p]
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"路线点格式不对：{text}（应写成 东,南，例如 20,31）")
    return int(parts[0]), int(parts[1])


def _parse_args():
    """解析命令行参数：窗口标题关键字、中心点坐标、走动范围、走动模式、路线点。"""
    parser = argparse.ArgumentParser(
        description="挂机遇敌脚本（单窗口）：中心点范围模式 / 路线循环模式"
    )
    parser.add_argument("window", nargs="?", default=WINDOW_NAME,
                        help="游戏窗口标题关键字（一般是角色名）")
    parser.add_argument("--mode", choices=(MODE_CENTER, MODE_ROUTE), default=None,
                        help="走动模式：center 中心点范围（默认）/ route 路线循环")
    parser.add_argument("--center", nargs=2, type=int, metavar=("EAST", "SOUTH"),
                        help=f"中心点模式下的遇敌中心点坐标，默认 {CENTER_POSITION[0]} {CENTER_POSITION[1]}")
    parser.add_argument("--range", dest="move_range", type=int,
                        help=f"中心点模式下允许偏离的范围，默认 {RANDOM_MOVE_SIZE}")
    parser.add_argument("--route", nargs="+", metavar="东,南",
                        help="路线模式的坐标点，按顺序循环，至少 2 个，例如 --route 20,31 25,31 30,35")
    parser.add_argument("--hp-safe", dest="hp_safe", type=int,
                        help=f"生命安全值，低于它暂停脚本，默认 {HP_SAFE_VALUE}（0 表示不检查）")
    parser.add_argument("--mp-safe", dest="mp_safe", type=int,
                        help=f"魔法安全值，低于它暂停脚本，默认 {MP_SAFE_VALUE}（0 表示不检查）")
    return parser.parse_args()


def main():
    """查找窗口 -> 确保小地图打开 -> 读取起点坐标 -> 按走动模式进入遇敌循环。"""
    print("==============脚本开始=================", flush=True)

    args = _parse_args()
    if not args.window:
        log("未指定窗口名：请传窗口标题关键字（如 python auto_walk_fight.py 申留真）", color="red")
        return False

    route_points = None
    if args.route:
        try:
            route_points = [_parse_route_point(text) for text in args.route]
        except ValueError as exc:
            log(f"{exc}，脚本退出", color="red")
            return False

    mode = args.mode
    if mode is None:
        mode = MODE_ROUTE if route_points else MODE_CENTER

    try:
        hwnd, label = prepare_window(args.window, args.center, args.move_range,
                                     args.hp_safe, args.mp_safe,
                                     mode, route_points)
    except SetupError as exc:
        log(f"{exc}，脚本退出", color="red")
        return False

    stop_event = threading.Event()
    try:
        fight_loop(hwnd, label, stop_event)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，停止脚本", color="yellow")
    finally:
        stop_event.set()

    log(f"挂机脚本已停止（本次共战斗 {battle_count} 次）", color="yellow")
    return True


if __name__ == "__main__":
    main()
