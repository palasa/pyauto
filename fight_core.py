"""挂机公共核心：画面判定 / 血魔读取 / 走到指定坐标 / 随机遇敌 / 传送恢复 / 场景操作锁。

本模块把两个老脚本里重复的部分抽出来：
    - auto_walk_fight.py（单窗口：中心点范围模式 + 路线循环模式）
    - money_kannabela.py（多组队伍：双人一组、定时丢卡）
抽出的都是两者一致、只与“单个游戏窗口 + 鼠标键盘”有关的部分；
队伍编排、暂停/继续、丢卡等业务逻辑留在各自的脚本里。

模块级配置全进程共享，启动前用 configure() 写入，运行期间只读：
    CENTER_POSITION / RANDOM_MOVE_SIZE   遇敌中心点与允许偏离范围
    HP_SAFE_VALUE / MP_SAFE_VALUE        安全血魔，0 表示不检查该项
    WALK_MODE / ROUTE_POINTS             走动模式（中心点 / 路线）

多组队伍并行时，所有“会动鼠标的动作”都必须先拿 scene_lock：
两组同时被系统传送/走位时会互相抢鼠标，把对方的路线点乱。
"""

import os
import random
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
# 这里必须改名导入：本模块自己也要提供同名 read_hp_mp 包装函数，
# 若按原名导入会在包装函数里调到自身造成无限递归（RecursionError）
from get_hp_mp_coordinate import get_location, read_hp_mp as _read_hp_mp_impl
from log_utils import log
from window_utils import (
    activate_window,
    find_first_window,
    find_game_window,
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
# 允许人物随机走动的范围：与中心点任一坐标差值不超过该值
RANDOM_MOVE_SIZE = 4

# ============ 走动模式 ============
# 中心点模式：在 CENTER_POSITION ± RANDOM_MOVE_SIZE 里随机走位（原有逻辑）
MODE_CENTER = "center"
# 路线模式：在 ROUTE_POINTS 之间按 A->B->C->…->A 循环走动
MODE_ROUTE = "route"
# 当前走动模式（启动时由 configure() 设置）
WALK_MODE = MODE_CENTER
# 路线模式的坐标点（东, 南），按顺序循环，至少 2 个
ROUTE_POINTS: tuple = ()
# 到达判定容差：两个方向的偏差都不超过该值就算到点（走位按格点击，可能差 1 格）
ROUTE_REACH_TOLERANCE = 1
# 一次朝目标点走位的步数上限，避免被障碍卡住时死循环
ROUTE_MAX_STEPS = 40
# 路线模式抖动开关：开启后把每趟直线的点逐个随机偏移，再按点逐点走过去
ROUTE_SHAKE_ENABLED = False
# 抖动格数（1~5）：每个点在自己前后左右 ±该值 的范围里随机偏一下
ROUTE_SHAKE_RANGE = 1
# 抖动格数上限（界面上「抖动数值」下拉菜单的最大值）
ROUTE_SHAKE_MAX_RANGE = 5
# 每个抖动路线点最多点几次（路线点只隔 1~2 格，正常 1~2 次就够，防止坐标读错时死点）
ROUTE_SHAKE_CLICK_LIMIT = 4
# 抖动走位每走几个点重新读一次坐标校准（只靠点击推算容易累积误差）
ROUTE_SHAKE_CALIBRATE_EVERY = 4

# 等待画面血蓝安全值：当前生命或魔法低于该值即暂停/停止本组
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
# 普通点击的节奏：移到落点后停留 CLICK_MOVE_DELAY 秒，点完停留 CLICK_DELAY 秒
CLICK_MOVE_DELAY = 0.5
CLICK_DELAY = 1.0
# 连续走位（走回程）时的点击节奏：移过去就点，几乎不停，看起来像一直按着方向键
WALK_MOVE_DELAY = 0.06
# 结算画面点击中心点后等待回到等待画面的超时（秒）
SETTLEMENT_WAIT_TIMEOUT = 3.0
# 不点击跳过的结算画面，等待它自动消失回到等待画面的超时（秒）
SETTLEMENT_AUTO_TIMEOUT = 20.0

# 结算画面跳过策略：进结算时是否点击中心点立刻跳过
# 关掉 = 每次都等结算自己消失；打开 = 每 SETTLE_SKIP_EVERY 次战斗里前 SETTLE_SKIP_TIMES 次点击跳过，
# 其余次数等待自动消失（避免两次战斗间隔太短被服务器判定异常而掉线）
SETTLE_SKIP_ENABLED = True
SETTLE_SKIP_EVERY = 10
SETTLE_SKIP_TIMES = 5
# 点击遇敌后等待进入战斗的超时（秒）：超时仍留在等待画面则下一轮重新点击
ENCOUNTER_WAIT_TIMEOUT = 6.0
# 战斗画面最长等待结算的秒数（超时仍未出结算则记日志，继续下一轮判定）
BATTLE_WAIT_TIMEOUT = 120.0
# 归位走位的最大步数，避免方向异常时死循环
WALK_MAX_STEPS = 8

# 被系统传送走后的判定范围：东 43~47 且 南 0~61（坎村挂机点的老规则，保留兼容）
TELEPORT_EAST_MIN, TELEPORT_EAST_MAX = 43, 47
TELEPORT_SOUTH_MIN, TELEPORT_SOUTH_MAX = 0, 61
# 随机传送检测（部分挂机点约每 50 分钟把角色扔到较远处）：
#   enabled 关掉时完全不做跳变判断，只保留上面坎村老规则
#   handle  auto=自动走回原位置；manual=暂停本组等人工走回后点继续
# 判定依据：相邻两次读到的坐标跳变超过 TELEPORT_JUMP_DISTANCE 格（正常走位一步 1~2 格）
TELEPORT_ENABLED = False
TELEPORT_AUTO = "auto"
TELEPORT_MANUAL = "manual"
TELEPORT_HANDLE = TELEPORT_AUTO
TELEPORT_JUMP_DISTANCE = 12
# 自动走回原位置时分几段走（每段最多 ROUTE_MAX_STEPS 步），应付传送后距离很远
TELEPORT_WALK_LEGS = 6

# 回村外路线：先对齐东 45，再对齐南 59，最后一路往西到东 < 30 出门
VILLAGE_TARGET_EAST = 45
VILLAGE_TARGET_SOUTH = 59
VILLAGE_DOOR_EAST = 30

# 传送后「走回原位置」的方案：界面下拉选择，默认坎村（沿用 money_kannabela.py 的三段回村走法）
# 各方案的分段走法，元素含义：
#   ("align_east", 45)      只走东西方向，把东坐标对齐到 45（南坐标不动）
#   ("align_south", 59)     只走南北方向，把南坐标对齐到 59（东坐标不动）
#   ("until_east_lt", 30)   一路往西走到 东 < 30（用于穿过村口）
#   ("origin_east", None)   把东坐标对齐到被传送前的原位置
#   ("origin_south", None)  把南坐标对齐到原位置
#   ("walk", (23, 36))      精确走到指定坐标
#   ("origin", None)        精确走回原位置
WALK_BACK_PLAN = "坎村"
WALK_BACK_PLAN_OPTIONS = ("魔大", "坎村", "砍猪", "沙滩", "石尼亚")
WALK_BACK_ROUTES = {
    # 坎村：先对齐东 45，再对齐南 59，然后一路往西到东 < 30 出门，最后走回原位置
    "坎村": (("align_east", VILLAGE_TARGET_EAST),
             ("align_south", VILLAGE_TARGET_SOUTH),
             ("until_east_lt", VILLAGE_DOOR_EAST),
             ("origin", None)),
    # 其余挂机点：先东西对齐、再南北对齐，最后精确走到原位置（避免斜着走被地形卡住）
    "魔大": (("origin_east", None), ("origin_south", None), ("origin", None)),
    "砍猪": (("origin_east", None), ("origin_south", None), ("origin", None)),
    "沙滩": (("origin_east", None), ("origin_south", None), ("origin", None)),
    "石尼亚": (("origin_east", None), ("origin_south", None), ("origin", None)),
}
# 走回方案每段的校准轮数上限（每轮先校准一次坐标，再连点若干下）
WALK_BACK_LEG_ROUNDS = 40
# 连续移动时两次点击之间的间隔（秒）：比默认 POLL_INTERVAL 小很多，走起来更像人在按方向键
WALK_CLICK_GAP = 0.12
# 一轮里最多连点几下再校准坐标（每下最多 4 格，约 0.5 秒，进战也能很快察觉）
WALK_BURST_CLICKS = 8
# 走回方案里「已经算到家」的距离：到坎村门口或离原位置这么近时遇敌，视为走回完成
WALK_HOME_DONE_DISTANCE = 10
# 走回方案的到达容差（格）
WALK_BACK_TOLERANCE = 1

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

# 各状态模板灰度图缓存：路径 -> 原始灰度图（多线程只读共享）
_template_cache: dict = {}

# 最近一次判定出的画面阶段（单窗口脚本用来驱动状态栏；多组脚本请用各自的 Party.stage）
current_stage = STAGE_UNKNOWN

# 场景操作锁：多组线程共用同一套鼠标键盘，同一时刻只允许一组在场景里走位/点击
scene_lock = threading.Lock()


class SetupError(Exception):
    """启动前的准备环节失败（找不到窗口、小地图打不开、读不到坐标等）。

    异常消息直接就是给用户看的原因，界面层可以原样显示。
    """


# ============ 配置 ============

def configure(center=None, move_range=None, hp_safe=None, mp_safe=None,
              mode=None, route_points=None, skip_settle=None,
              skip_every=None, skip_times=None, teleport=None,
              teleport_handle=None, walk_back_plan=None,
              shake=None, shake_range=None) -> None:
    """写入本模块的运行配置（启动前调用一次，运行期间不要改）。

    :param center: 遇敌中心点 (东, 南)；None 表示不改
    :param move_range: 允许偏离范围；None 表示不改
    :param hp_safe: 生命安全值（0 表示不检查）；None 表示不改
    :param mp_safe: 魔法安全值（0 表示不检查）；None 表示不改
    :param mode: MODE_CENTER / MODE_ROUTE；None 表示不改
    :param route_points: 路线点列表 [(东, 南), ...]，按顺序循环，至少 2 个且不能重复
    :param skip_settle: 结算画面是否点击中心点跳过；None 表示不改
    :param skip_every: 每几次战斗为一轮；None 表示不改
    :param skip_times: 每轮里点击跳过的次数；None 表示不改
    :param teleport: 该挂机点是否有随机传送；None 表示不改
    :param teleport_handle: 被传送后 auto 自动走回原位置 / manual 暂停等人工；None 表示不改
    :param walk_back_plan: 走回原位置的方案名（魔大/坎村/砍猪/沙滩/石尼亚）；None 表示不改
    :param shake: 路线模式是否开启抖动走位；None 表示不改
    :param shake_range: 抖动格数（1~5）；None 表示不改
    :raises SetupError: 配置非法
    """
    global CENTER_POSITION, RANDOM_MOVE_SIZE, HP_SAFE_VALUE, MP_SAFE_VALUE
    global WALK_MODE, ROUTE_POINTS
    global SETTLE_SKIP_ENABLED, SETTLE_SKIP_EVERY, SETTLE_SKIP_TIMES
    global TELEPORT_ENABLED, TELEPORT_HANDLE, WALK_BACK_PLAN
    global ROUTE_SHAKE_ENABLED, ROUTE_SHAKE_RANGE

    if center is not None:
        try:
            CENTER_POSITION = (int(center[0]), int(center[1]))
        except (TypeError, ValueError, IndexError):
            raise SetupError(f"中心点坐标格式不对：{center}（应为 (东, 南) 两个整数）")
    if move_range is not None:
        value = int(move_range)
        if value < 0:
            raise SetupError("走动范围不能为负数")
        RANDOM_MOVE_SIZE = value
    if hp_safe is not None:
        value = int(hp_safe)
        if value < 0:
            raise SetupError("生命安全值不能为负数")
        HP_SAFE_VALUE = value
    if mp_safe is not None:
        value = int(mp_safe)
        if value < 0:
            raise SetupError("魔法安全值不能为负数")
        MP_SAFE_VALUE = value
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
    if skip_settle is not None:
        SETTLE_SKIP_ENABLED = bool(skip_settle)
    if skip_every is not None:
        value = int(skip_every)
        if value < 1:
            raise SetupError("结算跳过的“每几次战斗”至少为 1")
        SETTLE_SKIP_EVERY = value
    if skip_times is not None:
        value = int(skip_times)
        if value < 0:
            raise SetupError("结算跳过的“跳过几次”不能为负数")
        SETTLE_SKIP_TIMES = value
    if SETTLE_SKIP_TIMES > SETTLE_SKIP_EVERY:
        raise SetupError(f"结算跳过次数（{SETTLE_SKIP_TIMES}）不能大于每轮战斗次数（{SETTLE_SKIP_EVERY}）")
    if teleport is not None:
        TELEPORT_ENABLED = bool(teleport)
    if teleport_handle is not None:
        handle = str(teleport_handle)
        if handle not in (TELEPORT_AUTO, TELEPORT_MANUAL):
            raise SetupError(f"未知的传送处理方式：{handle}（应为 auto 或 manual）")
        TELEPORT_HANDLE = handle
    if walk_back_plan is not None:
        plan = str(walk_back_plan)
        if plan not in WALK_BACK_ROUTES:
            raise SetupError(f"未知的走回方案：{plan}（可选 {('/'.join(WALK_BACK_PLAN_OPTIONS))}）")
        WALK_BACK_PLAN = plan
    if shake is not None:
        ROUTE_SHAKE_ENABLED = bool(shake)
    if shake_range is not None:
        value = int(shake_range)
        if value < 1 or value > ROUTE_SHAKE_MAX_RANGE:
            raise SetupError(f"抖动数值只能是 1~{ROUTE_SHAKE_MAX_RANGE}（收到 {shake_range}）")
        ROUTE_SHAKE_RANGE = value
    if WALK_MODE == MODE_ROUTE and len(ROUTE_POINTS) < 2:
        raise SetupError("路线模式至少需要 2 个坐标点（例如 A、B）")
    if ROUTE_POINTS and len(set(ROUTE_POINTS)) != len(ROUTE_POINTS):
        raise SetupError(f"路线点不能重复（否则会在原地反复“到达”空转）：{ROUTE_POINTS}")


def random_walk_range():
    """根据中心点与范围计算允许走动区域，返回 ((最小东, 最小南), (最大东, 最大南))。"""
    cx, cy = CENTER_POSITION
    return (cx - RANDOM_MOVE_SIZE, cy - RANDOM_MOVE_SIZE), (cx + RANDOM_MOVE_SIZE, cy + RANDOM_MOVE_SIZE)


def is_out_of_center(east: int, south: int) -> bool:
    """判断当前坐标与中心点的差值是否超出 RANDOM_MOVE_SIZE 范围。"""
    cx, cy = CENTER_POSITION
    return abs(east - cx) > RANDOM_MOVE_SIZE or abs(south - cy) > RANDOM_MOVE_SIZE


def is_teleported(east: int, south: int) -> bool:
    """判定当前坐标是否落在被系统传送走的区域（东 43~47 且 南 0~61）。"""
    return (TELEPORT_EAST_MIN <= east <= TELEPORT_EAST_MAX
            and TELEPORT_SOUTH_MIN <= south <= TELEPORT_SOUTH_MAX)


def coord_distance(a, b) -> int:
    """两点的走位距离（按格走，取曼哈顿距离）。"""
    return abs(int(a[0]) - int(b[0])) + abs(int(a[1]) - int(b[1]))


def is_teleport_jump(last, current) -> bool:
    """相邻两次读到的坐标跳变是否像是被系统随机传送。

    :param last: 上一次坐标 (东, 南)；None 表示还没有基准
    :param current: 本次坐标 (东, 南)
    """
    if not TELEPORT_ENABLED or last is None or current is None:
        return False
    return coord_distance(last, current) >= TELEPORT_JUMP_DISTANCE


def teleport_text() -> str:
    """当前随机传送设置的一句话说明（日志/界面用）。"""
    if not TELEPORT_ENABLED:
        return "该挂机点没有随机传送，不做跳变判断"
    if TELEPORT_HANDLE == TELEPORT_MANUAL:
        return "有随机传送：被传送后暂停本组，等人工走回后点继续"
    plan = WALK_BACK_PLAN
    if plan == "坎村":
        return (f"有随机传送：被传送后按「{plan}」方案自动走回原位置"
                f"（对齐东 {VILLAGE_TARGET_EAST} → 对齐南 {VILLAGE_TARGET_SOUTH}"
                f" → 往西出门 东 < {VILLAGE_DOOR_EAST} → 走回原位置）")
    return f"有随机传送：被传送后按「{plan}」方案自动走回原位置（先东西对齐 → 再南北对齐 → 走回原位置）"


def should_skip_settlement(battle_index: int) -> bool:
    """按“每 N 次战斗跳过 M 次”的策略，判断刚结束的第 battle_index 场要不要点中心点跳过结算。

    一轮从第 1 场开始：第 1~M 场点击跳过，第 M+1~N 场等结算自己消失，然后重新循环。
    关掉跳过开关（或 M 为 0）时一律返回 False，即每场都等结算自动结束。

    :param battle_index: 刚结束这场是第几场（从 1 开始，即 Party.battle_count）
    """
    if not SETTLE_SKIP_ENABLED or SETTLE_SKIP_TIMES <= 0:
        return False
    if SETTLE_SKIP_EVERY <= 0:
        return True
    index = max(1, int(battle_index))
    position = (index - 1) % SETTLE_SKIP_EVERY + 1
    return position <= SETTLE_SKIP_TIMES


def settle_skip_text() -> str:
    """当前结算跳过策略的一句话说明（日志/界面用）。"""
    if not SETTLE_SKIP_ENABLED:
        return "结算一律不点击，等待自动结束"
    if SETTLE_SKIP_TIMES <= 0:
        return "结算一律不点击，等待自动结束"
    if SETTLE_SKIP_TIMES >= SETTLE_SKIP_EVERY:
        return "每次结算都点击跳过"
    return f"每 {SETTLE_SKIP_EVERY} 次战斗点击跳过 {SETTLE_SKIP_TIMES} 次，其余等待自动结束"


# ============ 基础动作 ============

def _click(x, y, move_delay: float = 0.5, click_delay: float = 1.0) -> None:
    """在指定绝对坐标点击。

    不启动鼠标回弹锁定线程：点击前后不把光标拉回固定位置，用户可自由操作鼠标。
    move_delay 为移动到目标点后的停留秒数，click_delay 为点击后的停留秒数（均允许小数）。
    """
    pyautogui.moveTo(x, y)
    time.sleep(move_delay)
    pyautogui.click(x, y)
    time.sleep(click_delay)


def click_on_window(hwnd, abs_x, abs_y, label, desc, move_delay=None, click_delay=None) -> bool:
    """确认落点真的属于游戏窗口后再点击，避免窗口被别的程序盖住时点到别人身上。

    :param move_delay: 移动到落点后的停留秒数；None 用默认 0.5（连点走位时传很小的值）
    :param click_delay: 点击后的停留秒数；None 用默认 1.0（连点走位时传很小的值）
    :return: True 表示已点击；False 表示落点不在该窗口，本次跳过（调用方决定是否重试）
    """
    if not point_belongs_to_window(hwnd, abs_x, abs_y):
        log(f"[{label}] {desc} 的落点不在游戏窗口上（窗口可能被遮挡），本次跳过点击", color="yellow")
        return False
    _click(abs_x, abs_y,
           move_delay=CLICK_MOVE_DELAY if move_delay is None else move_delay,
           click_delay=CLICK_DELAY if click_delay is None else click_delay)
    return True


# ============ 场景操作锁 ============

def acquire_scene_lock(stop_event, label, reason) -> bool:
    """带停止信号地获取场景操作权；等待期间只轮询，不碰鼠标键盘。

    :param reason: 取锁用途（用于日志，如「回村走位」「点击遇敌」）
    :return: True 表示已拿到锁，调用方必须在 finally 中 release_scene_lock()；
        False 表示等待过程中收到本组停止信号。
    """
    waiting_logged = False
    while not stop_event.is_set():
        if scene_lock.acquire(blocking=False):
            if waiting_logged:
                log(f"[{label}] 场景操作权已空出，继续{reason}", color="green")
            return True
        if not waiting_logged:
            log(f"[{label}] 另一组正在操作场景，等待其完成后再{reason}", color="yellow")
            waiting_logged = True
        time.sleep(POLL_INTERVAL)
    return False


def release_scene_lock() -> None:
    """释放场景操作权（未持有时忽略，避免冒泡出 threading 异常）。"""
    try:
        scene_lock.release()
    except RuntimeError:
        pass


# ============ 三态画面判定 ============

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
        # 先点一下场景内地面（确保窗口拿到输入焦点），落点必须是游戏窗口才点
        rect = get_window_rect(hwnd)
        if not click_on_window(hwnd, rect[0] + 320, rect[1] + 266, "小地图", "点击脚下"):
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
    """截取结算弹窗标题条横带，米黄像素占比达标即判定为结算画面。"""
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


def detect_stage(hwnd, update_state: bool = True) -> str:
    """按优先级判定当前画面阶段，返回 STAGE_* 标识；三态均不匹配时返回 STAGE_UNKNOWN。

    判定顺序（前一级命中即短路返回）：
    1) 结算：标题条米黄占比达标即结算画面（排他）；
    2) 战斗中：battle 模板匹配达标；
    3) 等待：waiting 模板匹配达标。

    update_state=False 时只判定不写入 current_stage（界面读别的窗口时用，避免把状态带偏）。
    """
    global current_stage

    stage = STAGE_UNKNOWN
    if is_settlement(hwnd):
        stage = STAGE_SETTLEMENT
    elif is_battle(hwnd):
        stage = STAGE_BATTLE
    elif is_waiting(hwnd):
        stage = STAGE_WAITING
    if stage != STAGE_UNKNOWN and update_state:
        current_stage = stage
    return stage


def get_stage_label(stage=None) -> str:
    """返回状态栏要显示的阶段文案；未知阶段按「等待中」显示。"""
    stage = current_stage if stage is None else stage
    return STAGE_LABELS.get(stage, STAGE_LABELS[STAGE_WAITING])


def reset_current_stage() -> None:
    """把最近判定的画面阶段复位（界面每次点「开始执行」时调用）。"""
    global current_stage
    current_stage = STAGE_UNKNOWN


def wait_for_stage(hwnd, target_stages, stop_event, timeout: float | None = None,
                   pause_event=None) -> str:
    """轮询直到进入目标阶段之一；超时、停止信号或暂停信号置位时返回最后一次判定的阶段。"""
    start = time.time()
    stage = detect_stage(hwnd)
    while not stop_event.is_set() and stage not in target_stages:
        if pause_event is not None and pause_event.is_set():
            break
        if timeout is not None and time.time() - start > timeout:
            break
        time.sleep(POLL_INTERVAL)
        stage = detect_stage(hwnd)
    return stage


def wait_while_paused(pause_event, stop_event, label) -> bool:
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


# ============ 血魔读取 ============

# 血蓝读取复核：数值可疑（最大值为 0、与上次相差过大）时最多读几次确认
HP_MP_READ_ATTEMPTS = 3
# 每次复核读取之间的等待秒数（HUD 刷新需要一点时间）
HP_MP_CONFIRM_DELAY = 0.4
# 与上次成功读取的当前值相比，变化超过该比例即视为“波动可疑”，要多读几次确认
HP_MP_SWING_RATIO = 0.5

# 各窗口最近一次确认过的血蓝：hwnd -> ((当前生命, 最大生命), (当前魔法, 最大魔法))
_last_hp_mp: dict = {}


def read_hp_mp(hwnd, stage=None) -> tuple[int, int, int, int]:
    """读取单个窗口的生命/魔法，返回 (当前生命, 最大生命, 当前魔法, 最大魔法)。

    :param stage: 画面阶段；给定则按该状态对应的 HUD 坐标读，不给则战斗/等待两套坐标都试。
    """
    return _read_hp_mp_impl(hwnd, stage)


def reset_hp_mp_cache() -> None:
    """清空血蓝确认缓存（每次脚本启动时调用，避免沿用上一轮的值做波动判断）。"""
    _last_hp_mp.clear()


def _split_valid(values) -> tuple:
    """把一次读取拆成 (生命是否有效, 魔法是否有效)。

    最大值为 0 或当前值大于最大值，说明这一项这次没读全（HUD 刷新中途/被遮挡），
    不能当成真实的 0 值参与判定。
    """
    cur_hp, max_hp, cur_mp, max_mp = values
    hp_ok = max_hp > 0 and 0 <= cur_hp <= max_hp
    mp_ok = max_mp > 0 and 0 <= cur_mp <= max_mp
    return hp_ok, mp_ok


def _swing_big(new_value, last_pair) -> bool:
    """当前值与上次确认值相比是否波动过大（例如 990 -> 300 这种单次误读）。

    上次值低于安全值时不做波动判断：血蓝本来就会被打低，不能因为“变化大”而忽略。
    """
    if last_pair is None:
        return False
    last_cur = last_pair[0]
    if last_cur <= 0:
        return False
    return abs(new_value - last_cur) > last_cur * HP_MP_SWING_RATIO


def _pick_reading(samples, last_pair):
    """从多次采样里选出可信值：取出现次数最多的；次数相同取接近上次确认值的。

    :param samples: [(当前值, 最大值), ...]，只包含有效采样
    :param last_pair: 上次确认的 (当前值, 最大值)；没有历史时传 None
    :return: (当前值, 最大值)；没有任何有效采样时返回 None
    """
    if not samples:
        return None
    counts: dict = {}
    for pair in samples:
        counts[pair] = counts.get(pair, 0) + 1
    most = max(counts.values())
    leaders = [pair for pair, count in counts.items() if count == most]
    if len(leaders) == 1:
        return leaders[0]
    if last_pair is not None:
        return min(leaders, key=lambda pair: abs(pair[0] - last_pair[0]))
    return leaders[-1]


def read_hp_mp_confirmed(hwnd, stage=None) -> tuple:
    """多次读取血蓝并在数值可疑时复核，返回 ((当前生命, 最大生命) | None, (当前魔法, 最大魔法) | None)。

    规则：
    - 最大值为 0（该项没读到）的采样不参与判定，避免把“生命 0/0”当成真的没血；
    - 连续两次采样一致即确认；与上次确认值相差超过 HP_MP_SWING_RATIO 时也继续多读几次；
    - 多次采样互相矛盾时取出现次数最多的值，次数相同取接近上次确认值的（单次误读不会误暂停）；
    - 某一项始终没读到就返回 None，调用方不拿它做安全判断（本轮跳过该项）。
    """
    hp_samples = []
    mp_samples = []
    for attempt in range(HP_MP_READ_ATTEMPTS):
        values = read_hp_mp(hwnd, stage)
        hp_ok, mp_ok = _split_valid(values)
        if hp_ok:
            hp_samples.append((values[0], values[1]))
        if mp_ok:
            mp_samples.append((values[2], values[3]))

        last = _last_hp_mp.get(hwnd)
        last_hp = last[0] if last else None
        last_mp = last[1] if last else None
        # 两项都读到、且与上次确认值接近：直接采信，不必再读
        if (hp_samples and mp_samples and last_hp is not None and last_mp is not None
                and not _swing_big(hp_samples[-1][0], last_hp)
                and not _swing_big(mp_samples[-1][0], last_mp)):
            break

        stable = (
            len(hp_samples) >= 2 and hp_samples[-1] == hp_samples[-2]
            and len(mp_samples) >= 2 and mp_samples[-1] == mp_samples[-2]
        )
        if stable:
            hp_swing = _swing_big(hp_samples[-1][0], last_hp)
            mp_swing = _swing_big(mp_samples[-1][0], last_mp)
            if not hp_swing and not mp_swing:
                break
        if attempt < HP_MP_READ_ATTEMPTS - 1:
            time.sleep(HP_MP_CONFIRM_DELAY)

    hp_pair = _pick_reading(hp_samples, _last_hp_mp.get(hwnd, (None, None))[0])
    mp_pair = _pick_reading(mp_samples, _last_hp_mp.get(hwnd, (None, None))[1])
    if hp_pair is None and mp_pair is None:
        return None, None

    # 只把确认到的项写回缓存，没读到的那项保留上次值，供下次波动比较
    old_hp = _last_hp_mp.get(hwnd, (None, None))[0]
    old_mp = _last_hp_mp.get(hwnd, (None, None))[1]
    _last_hp_mp[hwnd] = (hp_pair if hp_pair is not None else old_hp,
                         mp_pair if mp_pair is not None else old_mp)
    return hp_pair, mp_pair


def safe_state(hwnd, label) -> tuple[bool, str]:
    """读取血魔并判断是否低于安全值，返回 (是否安全, 不安全说明)。

    生命/魔法分别多次复核后判定：某一项没读到时（例如只读到“生命 0/0”）不拿它做判断，
    避免一次错误读取就把整组暂停；两项都没读到则本轮跳过、下一轮重读。
    """
    hp_pair, mp_pair = read_hp_mp_confirmed(hwnd, STAGE_WAITING)
    if hp_pair is None and mp_pair is None:
        log(f"[{label}] 血蓝读取失败（生命与魔法都没读到），本轮跳过，下一轮重读", color="yellow")
        return True, ""

    hp_text = f"生命 {hp_pair[0]}/{hp_pair[1]}" if hp_pair else "生命 未读到"
    mp_text = f"魔法 {mp_pair[0]}/{mp_pair[1]}" if mp_pair else "魔法 未读到"
    log(f"[{label}] {hp_text} {mp_text}", color="white")

    unsafe = []
    if HP_SAFE_VALUE > 0 and hp_pair is not None and hp_pair[0] < HP_SAFE_VALUE:
        unsafe.append(f"生命 {hp_pair[0]}（安全值 {HP_SAFE_VALUE}）")
    if MP_SAFE_VALUE > 0 and mp_pair is not None and mp_pair[0] < MP_SAFE_VALUE:
        unsafe.append(f"魔法 {mp_pair[0]}（安全值 {MP_SAFE_VALUE}）")
    return (not unsafe), "；".join(unsafe)


def check_hp_mp_safe(hwnd, label) -> bool:
    """读取窗口当前生命/魔法，低于安全值时返回 False。"""
    ok, detail = safe_state(hwnd, label)
    if not ok:
        log(f"[{label}] 状态不足：{detail}", color="red")
    return ok


# ============ 走位 ============

def _walk_step(hwnd, direction_point, label="", gap=None) -> None:
    """在场景内点击指定方向格点走一步；direction_point 为 None 时跳过。

    :param gap: 传了就是「连续移动」模式：点完只停 gap 秒，鼠标几乎不回弹、不停顿，
                走起来像一直按着方向键；不传按普通节奏（默认 0.5 + 1.0 秒）
    """
    if direction_point is None:
        return
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, direction_point)
    if gap is None:
        click_on_window(hwnd, abs_x, abs_y, label, "走位点击")
        time.sleep(POLL_INTERVAL)
        return
    click_on_window(hwnd, abs_x, abs_y, label, "走位点击",
                    move_delay=WALK_MOVE_DELAY, click_delay=gap)


def _click_by_offset(hwnd, dx, dy, label, gap=None) -> None:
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
        _walk_step(hwnd, east_points[min(dx - 1, len(east_points) - 1)], label, gap)
    elif dx < 0:    # 目标在西边，往西走
        _walk_step(hwnd, west_points[min(-dx - 1, len(west_points) - 1)], label, gap)

    if dy > 0:      # 目标在南边，往南走
        _walk_step(hwnd, south_points[min(dy - 1, len(south_points) - 1)], label, gap)
    elif dy < 0:    # 目标在北边，往北走
        _walk_step(hwnd, north_points[min(-dy - 1, len(north_points) - 1)], label, gap)


def walk_back_to_center(hwnd, label, stop_event, pause_event=None) -> None:
    """偏离中心点范围后，按坐标偏差选择方向点击格点，逐步走回中心点附近。

    坐标只在等待画面读取：走一步后若已进入战斗/结算画面，则结束本次归位并交回主循环
    按阶段调度，不在战斗/结算界面读取坐标（该界面无坐标 HUD）。
    """
    cx, cy = CENTER_POSITION

    for _ in range(WALK_MAX_STEPS):
        if stop_event.is_set():
            return
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次归位", color="white")
            return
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

        if dx > 0:      # 偏东，往西走
            _click_by_offset(hwnd, -dx, 0, label)
        elif dx < 0:    # 偏西，往东走
            _click_by_offset(hwnd, -dx, 0, label)

        if dy > 0:      # 偏南，往北走
            _click_by_offset(hwnd, 0, -dy, label)
        elif dy < 0:    # 偏北，往南走
            _click_by_offset(hwnd, 0, -dy, label)

    log(f"[{label}] 归位步数已达上限，请确认人物位置", color="yellow")


def _line_points(start, target) -> list:
    """start→target 的直线逐格坐标点（不含起点、含终点；允许斜着走）。"""
    east, south = start
    target_east, target_south = target
    points = []
    while (east, south) != (target_east, target_south):
        if east != target_east:
            east += 1 if target_east > east else -1
        if south != target_south:
            south += 1 if target_south > south else -1
        points.append((east, south))
    return points


def build_shake_path(start, target, amplitude=None) -> list:
    """求「start→target 这一趟抖动走位」的实际路线（生成一次，之后严格按它走）。

    抖动是「沿着要走的这一条线小幅左右晃」：例如从 (177,135) 往南走到 (177,143)、
    抖动值 1 时，实际可能是 (176,136)、(176,137)、(177,138)、(177,139)、(178,140)、
    (177,141)、(178,142)、(177,143) —— 每一步照样往南进一格，但横向在 ±1 格里
    慢慢晃过去，最后回到路线点上。

    做法：把直线逐格算出来后，让横向偏移做一次随机游走（每步只变 -1/0/+1 格），
    并保证最后几步能把偏移收回 0，所以终点精确落在路线点上，偏移也不会累积。

    :param amplitude: 抖动（横向晃动）格数，默认取 ROUTE_SHAKE_RANGE（1~5）
    """
    amplitude = ROUTE_SHAKE_RANGE if amplitude is None else int(amplitude)
    amplitude = max(0, min(ROUTE_SHAKE_MAX_RANGE, amplitude))
    line = _line_points(start, target)
    if not line or amplitude <= 0:
        return list(line)

    # 横向轴：主方向是东西时横向是南北，主方向是南北时横向是东西
    lateral_south = abs(target[0] - start[0]) >= abs(target[1] - start[1])
    path = []
    offset = 0
    steps = len(line)
    for index, point in enumerate(line, 1):
        remaining = steps - index           # 后面还剩几步，决定这次最多能偏多少
        limit = min(amplitude, remaining)
        delta = random.choice((-1, 0, 1))
        new_offset = offset + delta
        if abs(new_offset) > limit:
            # 这步不能偏那么多：每次最多往回收一格，保证相邻两点只差一格
            if offset > 0:
                new_offset = offset - 1
            elif offset < 0:
                new_offset = offset + 1
            else:
                new_offset = 0
        new_offset = max(-limit, min(limit, new_offset))
        offset = new_offset
        if lateral_south:
            path.append((point[0], point[1] + offset))
        else:
            path.append((point[0] + offset, point[1]))
    return path


def build_shake_round(route_points, amplitude=None) -> list:
    """生成一整轮路线（A→B→C→…→A）的抖动路线，按段返回。

    一轮的路线只在回到起点时生成一次，之后严格按这些点走；走完一轮才重新算。
    """
    points = [tuple(point) for point in route_points]
    if len(points) < 2:
        return []
    segments = []
    for index, point in enumerate(points):
        next_point = points[(index + 1) % len(points)]
        segments.append(build_shake_path(point, next_point, amplitude))
    return segments


def _still_clickable(hwnd) -> bool:
    """还能不能在场景里点击走位？

    战斗/结算画面里点击毫无作用（只会让鼠标在屏幕上乱跳），所以每点一下之前先查这两项：
    先查最灵敏的战斗模板，再查结算标题条，两项都不命中才允许点击。
    这一项故意做得比 detect_stage 轻（不做等待画面的模板匹配），因为每个点击前都要查。
    """
    if is_battle(hwnd):
        return False
    return not is_settlement(hwnd)


def walk_shake_path(hwnd, points, label, stop_event, pause_event=None,
                    progress=None, start_index=0) -> str:
    """按抖动路线点逐点走过去（连续点击，不停顿，看起来像人一路小走）。

    路线点是「一轮开始时生成好的一条」，这里严格按它走，不重新生成；
    中途遇敌被打断就记下走到第几个点（progress["index"]），下次从那个点接着走。

    每个点、每一次点击之前都先确认还在等待画面：战斗/结算画面里点击毫无作用，
    只会让鼠标在屏幕上乱跳，所以一旦离开等待画面立刻收手交回主循环。

    每 ROUTE_SHAKE_CALIBRATE_EVERY 个点重新读一次坐标校准，避免连点累积误差。

    :param progress: 可选 dict，回传最后坐标 progress["loc"]、已走到的点序号 progress["index"]
    :param start_index: 从路线里的第几个点之后接着走（被打断后续走用）
    :return: arrived / left / failed / paused / stop
    """
    if not points:
        return "arrived"
    loc = get_location(hwnd)
    if loc is None:
        log(f"[{label}] 抖动走位读不到坐标，本次改为直接走去目标点", color="yellow")
        return "failed"
    east, south = loc
    if progress is not None:
        progress["loc"] = (east, south)
        progress["index"] = max(0, min(start_index, len(points)))

    for index, (target_east, target_south) in enumerate(points, 1):
        if index <= start_index:
            continue
        if index > 1 and index % ROUTE_SHAKE_CALIBRATE_EVERY == 1:
            if detect_stage(hwnd) != STAGE_WAITING:
                log(f"[{label}] 抖动走位中已离开等待画面，立刻停手交回主循环", color="white")
                return "left"
            fresh = get_location(hwnd)
            if fresh is not None:
                east, south = fresh
                if progress is not None:
                    progress["loc"] = (east, south)
        for _ in range(ROUTE_SHAKE_CLICK_LIMIT):
            if stop_event.is_set():
                return "stop"
            if pause_event is not None and pause_event.is_set():
                log(f"[{label}] 脚本已暂停，暂停本次抖动走位", color="white")
                return "paused"
            dx, dy = target_east - east, target_south - south
            if dx == 0 and dy == 0:
                break
            # 逐轴点击：每点一下之前都先确认没进战、没进结算
            for axis_dx, axis_dy in ((max(-4, min(4, dx)), 0), (0, max(-4, min(4, dy)))):
                if axis_dx == 0 and axis_dy == 0:
                    continue
                if not _still_clickable(hwnd):
                    log(f"[{label}] 抖动走位中已离开等待画面，立刻停手交回主循环", color="white")
                    return "left"
                _click_by_offset(hwnd, axis_dx, axis_dy, label, gap=WALK_CLICK_GAP)
                east += axis_dx
                south += axis_dy
                if progress is not None:
                    progress["loc"] = (east, south)
        if progress is not None:
            progress["index"] = index
    return "arrived"


def walk_to_point(hwnd, target, label, stop_event, pause_event=None) -> str:
    """在当前等待画面里朝目标坐标走位（直线），返回结果标识。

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


def walk_back_to_position(hwnd, target, label, stop_event, pause_event=None) -> str:
    """被随机传送后走回原位置：分段调用 walk_to_point，每段最多 ROUTE_MAX_STEPS 步。

    传送点位可能离原位置几十格，单段步数上限不够，所以连续走多段直到到达
    （中途遇敌/暂停/停止会立刻返回，交回主循环）。

    :return: 同 walk_to_point：arrived / left / failed / paused / stop / limits
    """
    for leg in range(TELEPORT_WALK_LEGS):
        result = walk_to_point(hwnd, target, label, stop_event, pause_event)
        if result != "limits":
            return result
        if leg < TELEPORT_WALK_LEGS - 1:
            log(f"[{label}] 回程第 {leg + 1} 段步数用尽仍未到原位置，接着走下一段", color="white")
    return "limits"


def walk_back_route(plan=None) -> tuple:
    """取指定方案的分段走法；未指定或未知时用当前设置（默认坎村）。"""
    name = plan or WALK_BACK_PLAN
    return WALK_BACK_ROUTES.get(name, WALK_BACK_ROUTES["坎村"])


def _route_text(steps, origin) -> str:
    """把方案的分段走法写成一句话，便于日志核对（origin 为原位置坐标）。"""
    parts = []
    for kind, value in steps:
        if kind == "align_east":
            parts.append(f"对齐东 {value}")
        elif kind == "align_south":
            parts.append(f"对齐南 {value}")
        elif kind == "until_east_lt":
            parts.append(f"一路往西到 东 < {value}")
        elif kind == "origin_east":
            parts.append(f"对齐东 {origin[0]}")
        elif kind == "origin_south":
            parts.append(f"对齐南 {origin[1]}")
        elif kind == "walk":
            parts.append(f"走到 东 {value[0]} 南 {value[1]}")
        elif kind == "origin":
            parts.append(f"走回原位置 东 {origin[0]} 南 {origin[1]}")
        else:
            parts.append(str(kind))
    return " → ".join(parts)


def _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event=None,
                   progress=None) -> str:
    """执行走回方案里的一段：先校准坐标，再连点移动，到点后再校准，直到达标。

    连续移动的样子更接近真人按方向键：两次点击之间只等 WALK_CLICK_GAP，
    每轮最多连点 WALK_BURST_CLICKS 下（每下最多 4 格）再重新读一次坐标校准，
    所以既不会每走几步停一下，也不会被挡路/偏移带偏。

    :param progress: 可选 dict，用来回传最后一次读到的坐标（progress["loc"]），
                     供调用方判断“在村口遇敌”算不算走回完成
    :return: arrived / left / failed / paused / stop / limits（同 walk_to_point）
    """
    for _ in range(WALK_BACK_LEG_ROUNDS):
        if stop_event.is_set():
            return "stop"
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次走回", color="white")
            return "paused"
        if detect_stage(hwnd) != STAGE_WAITING:
            log(f"[{label}] 已离开等待画面，暂停走回，交由主循环处理", color="white")
            return "left"
        loc = get_location(hwnd)
        if loc is None:
            log(f"[{label}] 坐标读取失败，暂停走回，下一轮接着走", color="yellow")
            return "failed"
        if progress is not None:
            progress["loc"] = loc
        east, south = loc

        if kind == "align_east":
            target_east, target_south = int(value), south
        elif kind == "align_south":
            target_east, target_south = east, int(value)
        elif kind == "until_east_lt":
            if east < int(value):
                return "arrived"
            # 目标就是“东 < value”，所以按 value-1 走，别停在 value 上
            target_east, target_south = int(value) - 1, south
        elif kind == "origin_east":
            target_east, target_south = origin[0], south
        elif kind == "origin_south":
            target_east, target_south = east, origin[1]
        elif kind == "walk":
            target_east, target_south = int(value[0]), int(value[1])
        elif kind == "origin":
            target_east, target_south = origin
        else:
            raise SetupError(f"未知的走回方案分段：{kind}")

        dx, dy = target_east - east, target_south - south
        if abs(dx) <= WALK_BACK_TOLERANCE and abs(dy) <= WALK_BACK_TOLERANCE:
            return "arrived"

        # 连续移动：按当前偏差估算还要点几下，一下一下连点，中途只偶尔看画面判定是否进战
        east_est, south_est = east, south
        for click_index in range(WALK_BURST_CLICKS):
            if stop_event.is_set():
                return "stop"
            if pause_event is not None and pause_event.is_set():
                log(f"[{label}] 脚本已暂停，暂停本次走回", color="white")
                return "paused"
            if click_index % 2 == 1 and detect_stage(hwnd) != STAGE_WAITING:
                if progress is not None:
                    progress["loc"] = (east_est, south_est)
                log(f"[{label}] 走到 东 {east_est} 南 {south_est} 进入战斗，本次走回结束", color="white")
                return "left"
            if abs(dx) <= WALK_BACK_TOLERANCE and abs(dy) <= WALK_BACK_TOLERANCE:
                break
            # 一次只走一个方向：先走偏得更远的那一边，另一边的点击会在移动中被吃掉
            # 剩下不到 4 格时按真实偏差点（1~4 格的箭头移动格数精确），避免 4 格一步来回越冲
            if abs(dx) >= abs(dy) and dx:
                step = 4 if dx > 4 else (-4 if dx < -4 else dx)
                _click_by_offset(hwnd, step, 0, label, gap=WALK_CLICK_GAP)
                dx -= step
                east_est += step
            elif dy:
                step = 4 if dy > 4 else (-4 if dy < -4 else dy)
                _click_by_offset(hwnd, 0, step, label, gap=WALK_CLICK_GAP)
                dy -= step
                south_est += step
            else:
                break
            if progress is not None:
                progress["loc"] = (east_est, south_est)

    log(f"[{label}] 本段（{kind}）校准 {WALK_BACK_LEG_ROUNDS} 轮仍未达标，本轮先放弃", color="yellow")
    return "limits"


def walk_back_by_plan(hwnd, origin, label, stop_event, pause_event=None, plan=None,
                      progress=None) -> str:
    """被随机传送后，按选定的方案（坎村/魔大/砍猪/沙滩/石尼亚）一段段走回原位置。

    坎村方案沿用 money_kannabela.py 的老走法：对齐东 45 → 对齐南 59 → 一路往西出门
    → 再走回原位置；其余方案为「先东西对齐 → 再南北对齐 → 走回原位置」。

    本路线上只要一步走出一场战斗（画面离开等待画面），就认为「走回任务已完成」，
    立刻返回 arrived 交回挂机主循环，不再保留目标重复走：
    常见的挂机点遇敌就会进战，继续硬走只会和已进战的画面抢鼠标。

    :param progress: 可选 dict，回传最后一次读到的坐标（progress["loc"]），
                     调用方据此把坐标基准更新到“实际所在位置”，避免误判成又传送了一次
    :return: arrived / failed / paused / stop / limits
    """
    name = plan or WALK_BACK_PLAN
    steps = walk_back_route(name)
    log(f"[{label}] 走回方案「{name}」：{_route_text(steps, origin)}", color="green")
    for index, (kind, value) in enumerate(steps, 1):
        leg_progress = {}
        result = _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event,
                                leg_progress)
        if progress is not None and leg_progress.get("loc") is not None:
            progress["loc"] = leg_progress["loc"]
        if result == "arrived":
            continue
        if result == "left":
            loc = leg_progress.get("loc")
            where = f"东 {loc[0]} 南 {loc[1]}" if loc else "路上"
            if loc is not None and _reached_home_area(loc, origin, name):
                log(f"[{label}] 走到 {where} 就进入战斗，已经到村口/原位置附近，"
                    f"本次回程结束，交回挂机循环", color="green")
            else:
                log(f"[{label}] 走到 {where} 就进入战斗，按约定视为本次回程结束，"
                    f"交回挂机循环", color="green")
            return "arrived"
        if result in ("paused", "stop"):
            return result
        log(f"[{label}] 走回方案第 {index}/{len(steps)} 段（{kind}）本轮回程中断：{result}", color="yellow")
        return result
    loc = get_location(hwnd)
    if loc is not None:
        if progress is not None:
            progress["loc"] = loc
        log(f"[{label}] 走回方案「{name}」全部完成，当前坐标：东 {loc[0]} 南 {loc[1]}", color="green")
    return "arrived"


def _reached_home_area(loc, origin, plan_name) -> bool:
    """遇敌打断回程时，判断当时是不是已经走到家了。

    坎村方案：走到村口（东 < VILLAGE_DOOR_EAST）就算到家；
    任意方案：离原位置不超过 WALK_HOME_DONE_DISTANCE 格也算到家。
    """
    if loc is None:
        return False
    if plan_name == "坎村" and loc[0] <= VILLAGE_DOOR_EAST:
        return True
    return coord_distance(loc, origin) <= WALK_HOME_DONE_DISTANCE


def walk_back_to_village(hwnd, label, stop_event, pause_event=None) -> None:
    """被系统传送走后，按三段路线连续走回坎村门口：
    1) 先对齐东 45；2) 再对齐南 59；3) 最后一路往西到东 < 30 出门。

    同样用连续移动（_walk_back_leg），不再每走一步停一下；到村口一进战斗即视为回村完成。
    """
    steps = (("align_east", VILLAGE_TARGET_EAST),
             ("align_south", VILLAGE_TARGET_SOUTH),
             ("until_east_lt", VILLAGE_DOOR_EAST))
    origin = (VILLAGE_TARGET_EAST, VILLAGE_TARGET_SOUTH)
    for kind, value in steps:
        result = _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event)
        if result == "arrived":
            continue
        if result in ("paused", "stop"):
            return
        log(f"[{label}] 回村中断（{result}），交回主循环按阶段调度", color="yellow")
        return
    log(f"[{label}] 已走出门口，回到坎村门口", color="green")


# ============ 遇敌 ============

def _random_region_point(region):
    """在给定相对矩形区域内随机取一个点，返回 (rel_x, rel_y)。"""
    rel_x = random.randint(region["left"], region["right"])
    rel_y = random.randint(region["top"], region["bottom"])
    return rel_x, rel_y


def click_random_encounter(hwnd, label, pause_event=None) -> bool:
    """在 AUTO_FIGHT 区域内随机点击一个点，触发随机遇敌进入战斗。

    :return: True 表示已点击；False 表示落点不在游戏窗口上（窗口被遮挡），本次没点成
    """
    rect = get_window_rect(hwnd)
    rel_x, rel_y = _random_region_point(rectangles.AUTO_FIGHT)
    abs_x, abs_y = to_absolute(rect, (rel_x, rel_y))
    log(f"[{label}] 等待画面，点击场景 ({rel_x}, {rel_y}) 尝试遇敌", color="green")
    return click_on_window(hwnd, abs_x, abs_y, label, "点击遇敌")


def click_center(hwnd, label, desc="点击中心点") -> bool:
    """点击人物脚下中心点（结算画面点它可以立刻结束结算）。"""
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, coodinates.CENTER)
    return click_on_window(hwnd, abs_x, abs_y, label, desc)


# ============ 启动准备 ============

def prepare_window(window_keyword, ensure_minimap=True) -> tuple:
    """查找窗口、激活、确保小地图打开并读取起点坐标。

    :param window_keyword: 窗口标题关键字（一般是角色名）
    :param ensure_minimap: 是否要求小地图打开并有坐标 HUD（读坐标的窗口必须为 True）
    :return: (hwnd, label)
    :raises SetupError: 任一环节失败，异常消息即给用户看的原因
    """
    label = window_keyword
    # 只认游戏客户端窗口：同名浏览器页面/登录器的标题里也可能含角色名，选错窗口会读不到血蓝
    hwnd = find_game_window(label)
    if hwnd is None:
        fallback = find_first_window(label)
        if fallback is not None:
            raise SetupError(
                f"标题含「{label}」的窗口存在，但不是游戏客户端窗口"
                f"（类名/尺寸不符，可能是浏览器页面或登录器），请关闭该窗口或换用角色名")
        raise SetupError(f"未找到标题形如「唯有魔力 …--{label}」的游戏窗口，请确认游戏窗口已打开")

    activate_window(hwnd)
    time.sleep(1)

    if ensure_minimap:
        if not ensure_minimap_open(hwnd):
            raise SetupError("小地图未能打开：请确认游戏窗口未被遮挡、能切到前台，且可正常按 Ctrl+S 呼出小地图")
        if get_location(hwnd) is None:
            raise SetupError("未能读取人物坐标：请确认游戏坐标 HUD 已显示后重试")
    return hwnd, label
