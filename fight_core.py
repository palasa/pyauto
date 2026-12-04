"""挂机公共核心：画面判定 / 血魔读取 / 走到指定坐标 / 随机遇敌 / 传送恢复 / 场景操作锁。

本模块把两个老脚本里重复的部分抽出来：
    - auto_walk_fight.py（单窗口：中心点范围模式 + 路线循环模式）
    - money_kannabela.py（多组队伍：双人一组、定时丢卡）
抽出的都是两者一致、只与“单个游戏窗口 + 鼠标键盘”有关的部分；
队伍编排、暂停/继续、丢卡等业务逻辑留在各自的脚本里。

模块级配置全进程共享，启动前用 configure() 写入，运行期间只读：
    CENTER_POSITION / RANDOM_MOVE_SIZE   遇敌中心点与允许偏离范围
    HP_SAFE_VALUE / MP_SAFE_VALUE        生命安全值 / 最低魔法，0 表示不检查该项
    MP_REFILL_VALUE                      补魔魔法：吃料理时把低于它的人全补一遍（0 = 同最低魔法）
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
import win32gui

import coordinates
import rectangles
import teleport_script
from digit_match import grab_region_gray
# 这里必须改名导入：本模块自己也要提供同名 read_hp_mp 包装函数，
# 若按原名导入会在包装函数里调到自身造成无限递归（RecursionError）
from get_hp_mp_coordinate import get_location, read_location, read_hp_mp as _read_hp_mp_impl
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
# 中心点模式：连续几次走位点击都没进战斗，就强制定位一次并往中心点走（界面上 1~5 的下拉）。
# 不按次数定位（LOCATE_EVERY=0）时这是唯一的自愈机制：一直没遇到怪说明位置/推算已经不对了。
CENTER_MISS_LIMIT = 5
CENTER_MISS_MIN = 1
CENTER_MISS_MAX = 5
# 中心点模式：一次预先生成多少步走动路径。按路径一格一格走，走完整条路径再重新定位、
# 重新生成下一条，避免每走一步都临时随机、走起来像原地打转。
CENTER_PATH_STEPS = 100
# 中心点模式：开局时角色离中心点超过这个格数（曼哈顿距离）就不让开始，
# 弹窗提示用户先手动把角色走到中心点附近；10 格以内则先走回中心点再开始随机走动。
CENTER_START_MAX_GAP = 10

# ============ 自动吃料理 / 喝血瓶 ============
# 血 / 魔低于安全值时，不立刻暂停本组：先从指定角色的背包里用一次料理/血瓶，
# 用上了（血魔回到安全线以上）就继续挂机，用不上才按原来的规则暂停。
# 物品在背包里靠图标模板识别（images/items/food_*.png / potion_*.png）。
AUTO_FOOD = False        # 是否自动吃料理（补魔法）
FOOD_HOLDER = ""         # 料理放在哪个角色的背包里（空表示没选）
AUTO_POTION = False      # 是否自动喝血瓶（补生命）
POTION_HOLDER = ""       # 血瓶放在哪个角色的背包里（空表示没选）

# ============ 自动叠水晶碎片 ============
# 每个角色各自计场次：打满 STACK_EVERY 场战斗后，在它下一场战斗开始时输入「/0 + 回车」，
# 让背包里的水晶/魔石叠起来（与丢卡无关，丢卡流程本身不再叠碎片）。0 表示不自动叠。
STACK_EVERY = 0

# ============ 走动模式 ============
# 中心点模式：在 CENTER_POSITION ± RANDOM_MOVE_SIZE 里随机走位（原有逻辑）
MODE_CENTER = "center"
# 路线模式：在 ROUTE_POINTS 之间按 A->B->C->…->A 循环走动
MODE_ROUTE = "route"
# 当前走动模式（启动时由 configure() 设置）
WALK_MODE = MODE_CENTER
# 路线模式的坐标点（东, 南），按顺序循环，至少 2 个
ROUTE_POINTS: tuple = ()
# 到达判定容差：两个方向的偏差都不超过该值就算到点（走位按格点击，可能差 1 格）。
# 界面上是 1~3 的下拉（ROUTE_TOLERANCE_*），默认 1：抖得厉害的路线可以放到 2~3，
# 推算坐标只要落在端点附近就算到点、直接往下个点走，不用非得踩在那一格上。
ROUTE_REACH_TOLERANCE = 1
ROUTE_TOLERANCE_MIN = 1
ROUTE_TOLERANCE_MAX = 3
# 一次朝目标点走位的步数上限，避免被障碍卡住时死循环
# 走位改成「每次只点一个方向角、只走一格」后，这里按格数算：留 80 格够走很长一段路线
ROUTE_MAX_STEPS = 80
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

# 等待画面血蓝安全值：当前生命或魔法低于该值即暂停/停止本组（界面上魔法这一项叫「最低魔法」）
HP_SAFE_VALUE = 200
# 最低魔法：只要有一个角色的魔法低于它，就按用户设置处理——勾了自动料理就吃料理，没勾就暂停
MP_SAFE_VALUE = 100
# 补魔魔法：一旦进入「自动吃料理」，本组里所有魔法低于这个值的人都要吃一遍；
# 填 0 表示跟最低魔法一样（就只补那些已经掉到最低线以下的人）
MP_REFILL_VALUE = 0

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
# 抢「场景操作权」的轮询间隔（秒）。原来用 POLL_INTERVAL=1 秒：
# 5 个窗口轮流点的时候，每一方都要白等最多 1 秒才轮到自己，结算画面因此多停好几秒。
SCENE_LOCK_POLL = 0.05
# 走位给「要进战斗的那一方」让位时，最多等这么久再去接回操作权（防止对方异常时卡死）
SCENE_LOCK_YIELD_TIMEOUT = 1.5
# 画面切换实测耗时：等待/结算 -> 战斗 约 0.5 秒，战斗 -> 结算 约 1 秒。
# 所以「刚点完的那一下」立刻截图必然是旧画面（白花一次截图、还要再等一整轮）。
# 改成先静等 SWITCH_GRACE 秒再截第一张（≈0.5 秒切换 + 一点余量），没变就按 0.45 秒补一张
# （正好落回原来 1 秒的节奏），之后回到 POLL_INTERVAL。这样每个切换点的截图次数不比原来多，
# 但通常能早 0.4~0.5 秒看到新画面，切换慢的时候也不比原来差。
SWITCH_GRACE = 0.55
SWITCH_FAST_POLL = 0.45
# 「点一下就等画面切换」的点击节奏（结算方向点、遇敌点）：移过去快速点下，真正的等待交给
# wait_for_stage，不再在点击函数里傻等 CLICK_MOVE_DELAY + CLICK_DELAY（1.5 秒）
CLICK_FAST_MOVE = 0.08
CLICK_FAST_AFTER = 0.10
# 普通点击的节奏：移到落点后停留 CLICK_MOVE_DELAY 秒，点完停留 CLICK_DELAY 秒
CLICK_MOVE_DELAY = 0.5
CLICK_DELAY = 1.0
# 按下到松开之间停多久（秒）：pyautogui 默认的 click 按下即松，游戏常常收不到这一下
# （表现就是「鼠标移过去了但没点下去」），所以统一改成按下-停-松开
CLICK_HOLD = 0.1
# 结算画面点四周方向点最多试几次：点完还是结算画面就再点，超过就等它自己消失
SETTLE_HEADING_ATTEMPTS = 3
# 方向点重试时落点随机偏几个像素：万一正好点在树/石头这类走不过去的地块上，旁边一点就能走
SETTLE_HEADING_JITTER = 6
# 连续走位（走回程）时的点击节奏：移过去就点，几乎不停，看起来像一直按着方向键
WALK_MOVE_DELAY = 0.06
# 结算画面点四周方向点后，等它关掉（进战斗 / 回等待画面）的超时（秒）：
# 实测点对了 0.5 秒内就进战斗；3 秒还没变就说明这一下没生效，早点重试比傻等 6 秒划算
SETTLE_MOVE_WAIT_TIMEOUT = 2.5
# 结算画面点中心点后等回到等待画面的超时（秒）：同样是 0.5 秒内切换，
# 留到 2.5 秒是为了保出 0.55 / 1.0 / 2.0 三次查看的机会（慢一点也能接住）
SETTLEMENT_WAIT_TIMEOUT = 2.5
# 不点击跳过的结算画面，等待它自动消失回到等待画面的超时（秒）
SETTLEMENT_AUTO_TIMEOUT = 20.0

# 结算画面设置（重新定位方式）：坐标只能从等待画面里的小地图读到，
# 所以只有「该重新定位」的那一场才需要真回到等待画面，其余场次点结算画面四周的方向点
# 直接走一格接下一场（见 click_battle_end_heading），全程不用读坐标。
#   LOCATE_MODE 决定重新定位那一场怎么回到等待画面：
#     wait  等结算画面自己消失（完全不点窗口，最稳，默认）
#     click 点一次窗口中央跳过结算（快；只每 N 场点一次，不会像以前那样每场都点）
LOCATE_MODE_WAIT = "wait"
LOCATE_MODE_CLICK = "click"
LOCATE_MODE = LOCATE_MODE_WAIT
LOCATE_MODES = (LOCATE_MODE_WAIT, LOCATE_MODE_CLICK)
# 结算画面四周的方向点：弹窗只挡中央，点这四个角就等于在场上往对应方向走一格
BATTLE_END_HEADING = {
    (1, 0): coordinates.BATTLE_END_HEADING_EAST,
    (-1, 0): coordinates.BATTLE_END_HEADING_WEST,
    (0, 1): coordinates.BATTLE_END_HEADING_SOUTH,
    (0, -1): coordinates.BATTLE_END_HEADING_NORTH,
}
# 重新定位（读真实坐标）的间隔：每打这么多场战斗读一次真实坐标，其余场次按上次坐标推算。
# 界面上是「不重新定位 / 1~10 次」的下拉，默认 10；0 表示完全不按次数定位
# （只有推算坐标走到路线端点时才强制读一次，尽量少点结算画面中央，避免掉线）。
LOCATE_EVERY = 10
LOCATE_EVERY_MIN = 0
LOCATE_EVERY_MAX = 10
# 点击遇敌后等待进入战斗的超时（秒）：超时仍留在等待画面则下一轮重新点击
ENCOUNTER_WAIT_TIMEOUT = 3.0
# 一次遇敌点击实际走几格（步步遇敌下固定一格，推算坐标据此记账）
ENCOUNTER_WALK_CELLS = 1
# 走位前确认结算画面已经彻底消失的最长等待（秒）：结算弹窗压在画面中间，
# 弹窗还在时点下去等于把结算点掉，点多了容易被判定异常掉线
SETTLE_CLEAR_TIMEOUT = 2.0
# 战斗画面最长等待结算的秒数（超时仍未出结算则记日志，继续下一轮判定）
BATTLE_WAIT_TIMEOUT = 120.0
# 归位走位的最大步数，避免方向异常时死循环
WALK_MAX_STEPS = 8
# 推算坐标朝中心点走回时的最大点击轮数（每轮最多 4 格）
ESTIMATE_WALK_ROUNDS = 8

# 被系统传送走后的判定范围：东 43~47 且 南 0~61（坎村挂机点的老规则，保留兼容）
TELEPORT_EAST_MIN, TELEPORT_EAST_MAX = 40, 47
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
# teleport.script 里每个走回方案对应的坐标表名字：一行一个方案，按顺序一个个走过去
TELEPORT_ROUTE_NAME = "kannabela"
TELEPORT_ROUTE_NAMES = {
    "坎村": "kannabela",
    "砍猪": "pig",
    "魔大": "magic_university",
    "沙滩": "beach",
    "石尼亚": "shiniya",
}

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
# 正在排队等这把锁的「急事」数量（结算/等待画面里要把人点进战斗的那一下）。
# 走位的一方每走一步都会看一眼这个数：有人在等就立刻让出操作权，
# 免得「一组在慢慢走位」把「另一组结算画面该点进战斗」硬生生拖几秒。
_scene_urgent = 0
_scene_urgent_guard = threading.Lock()


class SetupError(Exception):
    """启动前的准备环节失败（找不到窗口、小地图打不开、读不到坐标等）。

    异常消息直接就是给用户看的原因，界面层可以原样显示。
    """


# ============ 配置 ============

def configure(center=None, move_range=None, hp_safe=None, mp_safe=None,
              mode=None, route_points=None, locate_every=None, locate_mode=None,
              teleport=None, teleport_handle=None, walk_back_plan=None,
              shake=None, shake_range=None, route_tolerance=None,
              center_miss_limit=None, auto_food=None, food_holder=None,
              auto_potion=None, potion_holder=None, stack_every=None,
              mp_refill=None) -> None:
    """写入本模块的运行配置（启动前调用一次，运行期间不要改）。

    :param center: 遇敌中心点 (东, 南)；None 表示不改
    :param move_range: 允许偏离范围；None 表示不改
    :param hp_safe: 生命安全值（0 表示不检查）；None 表示不改
    :param mp_safe: 最低魔法（0 表示不检查）；None 表示不改
    :param mp_refill: 补魔魔法：进入自动吃料理后，魔法低于它的人全部补一遍
        （0 表示跟最低魔法一样）；None 表示不改
    :param mode: MODE_CENTER / MODE_ROUTE；None 表示不改
    :param route_points: 路线点列表 [(东, 南), ...]，按顺序循环，至少 2 个且不能重复
    :param locate_every: 每几次战斗重新读一次真实坐标（0 = 不按次数定位，1~10）；
        None 表示不改
    :param locate_mode: 进结算后怎么关掉它 wait 等它自己消失 / click 点窗口中央跳过；None 表示不改
    :param route_tolerance: 判定「走到路线端点」的容差格数（1~3）；None 表示不改
    :param center_miss_limit: 中心点模式连续几次走位没进战斗就强制定位回中心（1~5）；
        None 表示不改
    :param teleport: 该挂机点是否有随机传送；None 表示不改
    :param teleport_handle: 被传送后 auto 自动走回原位置 / manual 暂停等人工；None 表示不改
    :param walk_back_plan: 走回原位置的方案名（魔大/坎村/砍猪/沙滩/石尼亚）；None 表示不改
    :param shake: 路线模式是否开启抖动走位；None 表示不改
    :param shake_range: 抖动格数（1~5）；None 表示不改
    :param auto_food: 是否自动吃料理（血魔低于安全值时先补魔法）；None 表示不改
    :param food_holder: 料理放在哪个角色的背包里；None 表示不改
    :param auto_potion: 是否自动喝血瓶；None 表示不改
    :param potion_holder: 血瓶放在哪个角色的背包里；None 表示不改
    :param stack_every: 每个角色每打满几场战斗就叠一次水晶碎片（0 = 不自动叠）；None 表示不改
    :raises SetupError: 配置非法
    """
    global CENTER_POSITION, RANDOM_MOVE_SIZE, HP_SAFE_VALUE, MP_SAFE_VALUE
    global WALK_MODE, ROUTE_POINTS
    global LOCATE_EVERY, LOCATE_MODE, ROUTE_REACH_TOLERANCE, CENTER_MISS_LIMIT
    global TELEPORT_ENABLED, TELEPORT_HANDLE, WALK_BACK_PLAN
    global ROUTE_SHAKE_ENABLED, ROUTE_SHAKE_RANGE
    global AUTO_FOOD, FOOD_HOLDER, AUTO_POTION, POTION_HOLDER, STACK_EVERY
    global MP_REFILL_VALUE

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
            raise SetupError("最低魔法不能为负数")
        MP_SAFE_VALUE = value
    if mp_refill is not None:
        value = int(mp_refill)
        if value < 0:
            raise SetupError("补魔魔法不能为负数（0 表示跟最低魔法一样）")
        MP_REFILL_VALUE = value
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
    if locate_every is not None:
        value = int(locate_every)
        if value < LOCATE_EVERY_MIN or value > LOCATE_EVERY_MAX:
            raise SetupError(f"重新定位间隔只能是 {LOCATE_EVERY_MIN}~{LOCATE_EVERY_MAX} 次战斗"
                             f"（0 表示不按次数定位，收到 {locate_every}）")
        LOCATE_EVERY = value
    if locate_mode is not None:
        mode_text = str(locate_mode)
        if mode_text not in LOCATE_MODES:
            raise SetupError(f"未知的重新定位方式：{mode_text}（应为 wait 或 click）")
        LOCATE_MODE = mode_text
    if route_tolerance is not None:
        value = int(route_tolerance)
        if value < ROUTE_TOLERANCE_MIN or value > ROUTE_TOLERANCE_MAX:
            raise SetupError(f"端点容差只能是 {ROUTE_TOLERANCE_MIN}~{ROUTE_TOLERANCE_MAX} 格"
                             f"（收到 {route_tolerance}）")
        ROUTE_REACH_TOLERANCE = value
    if center_miss_limit is not None:
        value = int(center_miss_limit)
        if value < CENTER_MISS_MIN or value > CENTER_MISS_MAX:
            raise SetupError(f"连续无战斗次数只能是 {CENTER_MISS_MIN}~{CENTER_MISS_MAX}"
                             f"（收到 {center_miss_limit}）")
        CENTER_MISS_LIMIT = value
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
    if auto_food is not None:
        AUTO_FOOD = bool(auto_food)
    if food_holder is not None:
        FOOD_HOLDER = str(food_holder).strip()
    if auto_potion is not None:
        AUTO_POTION = bool(auto_potion)
    if potion_holder is not None:
        POTION_HOLDER = str(potion_holder).strip()
    if stack_every is not None:
        value = int(stack_every)
        if value < 0:
            raise SetupError("自动叠碎片的场次不能为负数（0 表示不自动叠碎片）")
        STACK_EVERY = value
    if AUTO_FOOD and not FOOD_HOLDER:
        raise SetupError("勾了「自动吃料理」就必须选料理在哪个角色的背包里")
    if AUTO_POTION and not POTION_HOLDER:
        raise SetupError("勾了「自动喝血瓶」就必须选血瓶在哪个角色的背包里")
    if MP_REFILL_VALUE > 0 and MP_SAFE_VALUE > 0 and MP_REFILL_VALUE < MP_SAFE_VALUE:
        raise SetupError(f"补魔魔法（{MP_REFILL_VALUE}）不能小于最低魔法（{MP_SAFE_VALUE}）："
                         f"补魔是要把魔法补回去，目标值得比最低线高")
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
    key = route_key(plan)
    if plan == "坎村":
        return (f"有随机传送：被传送后按「{plan}」方案走回原位置"
                f"（按 teleport.script 里 {key} 的坐标点一个个走过去；"
                f"还没有坐标表时先用老走法：对齐东 {VILLAGE_TARGET_EAST} → 对齐南 "
                f"{VILLAGE_TARGET_SOUTH} → 往西出门 东 < {VILLAGE_DOOR_EAST}，边走边记下来）")
    return (f"有随机传送：被传送后按「{plan}」方案走回原位置"
            f"（按 teleport.script 里 {key} 的坐标点一个个走过去；还没有坐标表时"
            f"先东西对齐 → 再南北对齐 → 走回原位置，边走边记下来）")


def mp_refill_value() -> int:
    """吃料理时实际用来判断「补到多少」的魔法阈值：补魔魔法填 0 时就等于最低魔法。"""
    return MP_REFILL_VALUE if MP_REFILL_VALUE > 0 else MP_SAFE_VALUE


def item_text() -> str:
    """当前料理/血瓶自动使用设置的一句话说明（日志用）。"""
    parts = []
    if AUTO_FOOD:
        parts.append(f"魔法低于最低魔法 {MP_SAFE_VALUE} 时自动吃 {FOOD_HOLDER or '（未选角色）'} "
                     f"包里的料理，魔法低于补魔魔法 {mp_refill_value()} 的人全补一遍")
    if AUTO_POTION:
        parts.append(f"生命低于 {HP_SAFE_VALUE} 时自动喝 {POTION_HOLDER or '（未选角色）'} 包里的血瓶")
    if not parts:
        return "不自动用料理/血瓶（低于最低血魔直接暂停）"
    return "；".join(parts)


def stack_text() -> str:
    """当前自动叠碎片设置的一句话说明（日志用）。"""
    if STACK_EVERY <= 0:
        return "自动叠碎片：未开启（不叠水晶碎片）"
    return (f"自动叠碎片：每个角色每打满 {STACK_EVERY} 场战斗，"
            f"在它下一场战斗开始时输入 /0 回车叠一次")


def should_locate(battles_since_locate: int) -> bool:
    """距上一次真实定位又打了这么多场之后，要不要重新读一次真实坐标。

    每 LOCATE_EVERY 场读一次，其余场次用「上次坐标 + 走位偏移」推算。
    LOCATE_EVERY=0（界面选「不重新定位」）时完全不按次数定位，只有推算坐标
    走到路线端点时才强制定位一次，不走这个间隔判断。

    :param battles_since_locate: 距上次定位又打了几场（0 表示刚定位过）
    """
    if LOCATE_EVERY <= 0:
        return False
    return int(battles_since_locate) >= LOCATE_EVERY


def locate_mode_text() -> str:
    """重新定位那一场怎么回到等待画面的一句话说明（日志/界面用）。"""
    if LOCATE_MODE == LOCATE_MODE_CLICK:
        return "点一次窗口中央跳过结算"
    return "等结算画面自己消失"


def locate_text() -> str:
    """当前重新定位策略的一句话说明（日志用）。"""
    if LOCATE_EVERY <= 0:
        if WALK_MODE == MODE_CENTER:
            return ("不按战斗次数重新定位：按预生成的 "
                    f"{CENTER_PATH_STEPS} 步路径一格一格走，走完整条路径才强制定位一次"
                    f"（{locate_mode_text()}后读坐标，然后重新生成下一条路径）；"
                    f"连续 {CENTER_MISS_LIMIT} 次走位都没进战斗也会强制定位并走回中心点")
        return ("不按战斗次数重新定位：全程按推算坐标走，只有推算坐标走到路线端点时"
                f"才强制定位一次（{locate_mode_text()}后读坐标）")
    every = "每场都" if LOCATE_EVERY <= 1 else f"每 {LOCATE_EVERY} 次战斗"
    if WALK_MODE == MODE_CENTER:
        tail = (f"走路按预生成的 {CENTER_PATH_STEPS} 步路径（每步一格、不超出走动范围），"
                f"走完一条就重新定位并重新生成；其余场次也在结算画面点方向点走一格接下一场")
    else:
        tail = "其余场次点结算画面四周的方向点走一格接下一场，坐标按推算，走到路线点再校准"
    return (f"{every}重新定位一次（{locate_mode_text()}后读坐标）；"
            f"{tail}")


# ============ 基础动作 ============

def _press(x, y, hold=None) -> None:
    """按下、停 hold 秒、松开：比 pyautogui.click 更接近真人按一下，游戏才收得到。

    pyautogui.click 是「按下立刻松开」（几十微秒），本游戏（DirectX 全屏窗口）
    经常把这么短的点击吃掉，表现就是鼠标移到了落点却没有点下去。
    """
    wait = CLICK_HOLD if hold is None else max(0.0, float(hold))
    pyautogui.mouseDown(x, y)
    try:
        time.sleep(wait)
    finally:
        pyautogui.mouseUp(x, y)


def _click(x, y, move_delay: float = 0.5, click_delay: float = 1.0, hold=None,
           nudge: bool = True) -> None:
    """在指定绝对坐标点击。

    不启动鼠标回弹锁定线程：点击前后不把光标拉回固定位置，用户可自由操作鼠标。
    move_delay 为移动到目标点后的停留秒数，click_delay 为点击后的停留秒数（均允许小数），
    hold 为按住时长（默认 CLICK_HOLD），太短的点击游戏会漏收。
    nudge 为 True 时先偏开几像素再回到落点，保证游戏能收到一次真正的鼠标移动。
    """
    if nudge:
        # 光标本来就停在同一个落点上时（上一场刚点过这里），系统不会产生新的鼠标移动，
        # 游戏认不出这次点的是哪一格，表现就是「鼠标在那儿、点下去没反应」。
        # 先偏开几个像素再回到落点，保证有一次真正的移动事件。
        pyautogui.moveTo(x + 9, y + 7)
        time.sleep(0.03)
    pyautogui.moveTo(x, y)
    time.sleep(move_delay)
    _press(x, y, hold)
    time.sleep(click_delay)


def click_on_window(hwnd, abs_x, abs_y, label, desc, move_delay=None, click_delay=None,
                    ensure_foreground=True) -> bool:
    """确认落点真的属于游戏窗口后再点击，避免窗口被别的程序盖住时点到别人身上。

    :param move_delay: 移动到落点后的停留秒数；None 用默认 0.5（连点走位时传很小的值）
    :param click_delay: 点击后的停留秒数；None 用默认 1.0（连点走位时传很小的值）
    :param ensure_foreground: 点之前先确认窗口在前台。不在前台时这一下常被系统当成
        「激活窗口」吃掉、游戏收不到，多窗口同时挂机互相抢前台时最容易出现；
        万一切不过去（游戏以管理员身份运行、本程序权限更低时会这样）仍然照常点击
    :return: True 表示已点击；False 表示落点不在该窗口，本次跳过
    """
    if not point_belongs_to_window(hwnd, abs_x, abs_y):
        log(f"[{label}] {desc} 的落点不在游戏窗口上（窗口可能被遮挡），本次跳过点击", color="yellow")
        return False
    if ensure_foreground and win32gui.GetForegroundWindow() != hwnd:
        if not activate_window(hwnd):
            _warn_foreground_once(label, desc)
    _click(abs_x, abs_y,
           move_delay=CLICK_MOVE_DELAY if move_delay is None else move_delay,
           click_delay=CLICK_DELAY if click_delay is None else click_delay)
    return True


def _warn_foreground_once(label, desc) -> None:
    """「窗口切不到前台」只提示一次，免得每点一下就刷一行。"""
    if label in _FOREGROUND_WARNED:
        return
    _FOREGROUND_WARNED.add(label)
    log(f"[{label}] {desc} 前窗口没能切到前台（游戏可能以管理员身份运行、本程序权限更低），"
        f"仍照常点击", color="yellow")


# ============ 场景操作锁 ============

def _scene_urgent_add(delta: int) -> None:
    """加减「有急事在排队」的计数（负数也不会低于 0）。"""
    global _scene_urgent
    with _scene_urgent_guard:
        _scene_urgent = max(0, _scene_urgent + delta)


def scene_urgent_waiting() -> bool:
    """现在有没有别的组正等着把角色点进战斗（走位的一方据此让位）。"""
    return _scene_urgent > 0


def _read_loc_once(hwnd) -> tuple:
    """单次读小地图坐标（不重试）：认不出来 / 截图失败都返回 None。

    走位每一步都要看一眼坐标，而 get_location 认不出来会重试 3 次（0.6 秒以上），
    每步都这么等就把走位拖成龟速；走位本来有推算坐标兜底，所以这里失败就算了。
    """
    try:
        loc = read_location(hwnd)
    except Exception:            # 窗口句柄失效 / 截图失败：一律当成读不到
        return None
    if loc is None:
        return None
    return (int(loc[0]), int(loc[1]))


def acquire_scene_lock(stop_event, label, reason, urgent=False) -> bool:
    """带停止信号地获取场景操作权；等待期间只轮询，不碰鼠标键盘。

    :param reason: 取锁用途（用于日志，如「回村走位」「点击遇敌」）
    :param urgent: True 表示这一下是「把角色点进战斗」的急事（结算方向点 / 遇敌点击 /
        定位点击）。急事会在排队期间挂上标记，正在走位的组走完当前这一步就让位，
        不用等它把整段路走完。
    :return: True 表示已拿到锁，调用方必须在 finally 中 release_scene_lock()；
        False 表示等待过程中收到本组停止信号。
    """
    waiting_logged = False
    marked = False
    try:
        while not stop_event.is_set():
            if scene_lock.acquire(blocking=False):
                if marked:
                    _scene_urgent_add(-1)
                    marked = False
                if waiting_logged:
                    log(f"[{label}] 场景操作权已空出，继续{reason}", color="green")
                return True
            if urgent and not marked:
                _scene_urgent_add(1)
                marked = True
            if not waiting_logged:
                log(f"[{label}] 另一组正在操作场景，等待其完成后再{reason}", color="yellow")
                waiting_logged = True
            time.sleep(SCENE_LOCK_POLL)
        return False
    finally:
        if marked:
            _scene_urgent_add(-1)


def try_acquire_scene_lock() -> bool:
    """试着立刻拿到场景操作权（不排队、不打日志），拿不到就返回 False。

    给「错过这一次也没关系」的动作用（比如自动叠碎片：这一场拿不到就下一场再叠），
    避免为了一个可等的动作在别人丢卡时把本组主循环卡住几十秒。

    :return: True 表示拿到了，调用方必须 release_scene_lock()
    """
    return scene_lock.acquire(blocking=False)


def yield_scene_lock(stop_event, label, reason) -> bool:
    """走位中途让位：有组在等「把角色点进战斗」时先放开操作权，让它点完再接回。

    只在「一直持有操作权走位」的循环里调用（每步一次，开销只是一次计数判断），
    没人排队时什么都不做。让位期间对方通常 0.2~0.5 秒就点完，
    比让它在外面干等自己走完整段路快得多。

    :return: True 表示操作权已重新拿到（或本来就不需要让位）；False 表示收到停止信号
    """
    if stop_event.is_set():
        return False
    if not scene_urgent_waiting():
        return True
    release_scene_lock()
    deadline = time.time() + SCENE_LOCK_YIELD_TIMEOUT
    # 等对方真的拿到（它一拿到就会清掉标记），超过上限就不等了，直接排队接回
    while not stop_event.is_set() and scene_urgent_waiting() and time.time() < deadline:
        time.sleep(SCENE_LOCK_POLL)
    return acquire_scene_lock(stop_event, label, reason)


def release_scene_lock() -> None:
    """释放场景操作权（未持有时忽略，避免冒泡出 threading 异常）。"""
    try:
        scene_lock.release()
    except RuntimeError:
        pass


def window_is_foreground(hwnd) -> bool:
    """这个窗口现在是不是系统前台窗口。

    键盘输入（typewrite / press / hotkey）没有「发给谁」的概念，一律打在当前前台窗口上，
    所以敲键盘之前必须先确认前台还是自己这个游戏窗口，否则整串按键会落到别的窗口上。
    """
    if not hwnd:
        return False
    try:
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:            # 句柄已失效
        return False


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


def wait_seconds(seconds: float, stop_event, pause_event=None) -> bool:
    """可被停止/暂停打断的纯等待（不截任何图）；返回 False 表示中途被打断。"""
    end = time.time() + max(0.0, seconds)
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        if pause_event is not None and pause_event.is_set():
            return False
        remain = end - time.time()
        if remain <= 0:
            return True
        time.sleep(min(0.1, remain))


def wait_for_stage(hwnd, target_stages, stop_event, timeout: float | None = None,
                   pause_event=None, grace: float | None = None,
                   first_interval: float | None = None) -> str:
    """轮询直到进入目标阶段之一；超时、停止信号或暂停信号置位时返回最后一次判定的阶段。

    :param grace: 先静等这么多秒再截第一张图。刚点完的那一下画面还在切换（实测约 0.5 秒），
        立刻截图必然还是旧画面：白花一次截图、还要再等一整轮。传 SWITCH_GRACE 可省这一张。
    :param first_interval: 过渡期的第二次轮询间隔（秒），之后自动回到 POLL_INTERVAL。
        用在「画面应该很快就变」的切换点上，只加密这一下，不整体提高截图频率。
    """
    start = time.time()
    if grace:
        if not wait_seconds(grace, stop_event, pause_event):
            return STAGE_UNKNOWN
    stage = detect_stage(hwnd)
    interval = POLL_INTERVAL if first_interval is None else float(first_interval)
    while not stop_event.is_set() and stage not in target_stages:
        if pause_event is not None and pause_event.is_set():
            break
        wait = max(0.05, interval)
        if timeout is not None:
            remain = timeout - (time.time() - start)
            if remain <= 0:
                break
            wait = min(wait, remain)     # 别越过超时点再多截一张
        if not wait_seconds(wait, stop_event, pause_event):
            break
        if timeout is not None and time.time() - start >= timeout - 1e-6:
            break                        # 刚好等到超时点：不再截图，交给调用方重试
        if interval < POLL_INTERVAL:
            interval = POLL_INTERVAL     # 过渡期只快查一次，之后回到常规节奏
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
# 血蓝 HUD 在战斗画面里整体上移了几像素，这三个阶段各有自己的读数坐标
HP_MP_HUD_STAGES = (STAGE_BATTLE, STAGE_WAITING, STAGE_SETTLEMENT)
# 战斗画面里复查血魔的间隔（秒）：画面判定仍按 POLL_INTERVAL 走，血魔单独按这个节奏，
# 只有读 6 个窗口这点小区域（约 0.15 秒），不影响画面轮询的截图频率
BATTLE_SAFE_POLL = 3.0
# 战斗中血魔不足时最多押后多少秒再暂停（秒）：战斗里开不了背包，先等脱战补料理/血瓶；
# 超过这个时间还在打、补不上，才按血魔不足暂停本组（防止一直等下去）
AUTO_ITEM_DEFER_TIMEOUT = 180.0
# 「该补却一次没补上」（背包没打开/画面没停稳/操作权被占）时最多重试多少秒再暂停：
# 一次 Ctrl+E 没生效不该让整组停下来，但也不能无限重试
AUTO_ITEM_RETRY_TIMEOUT = 30.0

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


def read_hp_mp_values(hwnd, stage=None) -> tuple:
    """读一次血蓝并做有效性过滤，返回 ((当前生命, 最大生命) | None, (当前魔法, 最大魔法) | None)。

    给「按角色决定给谁吃料理/血瓶」用：只读一次、速度快，某一项没读全就返回 None，
    调用方不拿 None 做「缺」的判断（宁可这一轮不吃，也不能对着满血满蓝乱点）。
    """
    stage = stage if stage in HP_MP_HUD_STAGES else STAGE_WAITING
    vals = read_hp_mp(hwnd, stage)
    hp_ok, mp_ok = _split_valid(vals)
    if not (hp_ok or mp_ok):
        # 战斗/等待两套 HUD 坐标都试一遍（读空说明这一项这次没读到）
        vals = read_hp_mp(hwnd, None)
        hp_ok, mp_ok = _split_valid(vals)
    hp_pair = (vals[0], vals[1]) if hp_ok else None
    mp_pair = (vals[2], vals[3]) if mp_ok else None
    return hp_pair, mp_pair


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


def safe_state(hwnd, label, stage=None, quick=False) -> tuple[bool, str]:
    """读取血魔并判断是否低于安全值，返回 (是否安全, 不安全说明)。

    生命/魔法分别多次复核后判定：某一项没读到时（例如只读到“生命 0/0”）不拿它做判断，
    避免一次错误读取就把整组暂停；两项都没读到则本轮跳过、下一轮重读。

    :param stage: 当前画面阶段；战斗画面的血蓝在 HUD 里位置略低，要按阶段取坐标
    :param quick: 只读一次、不复核也不打印数值。结算画面要在点掉弹窗之前先查一次血魔，
        多次复核会拖到结算画面自己消失，所以这里走快路；读不到仍按安全处理。
    """
    stage = stage if stage in HP_MP_HUD_STAGES else STAGE_WAITING
    if quick:
        vals = read_hp_mp(hwnd, stage)
        hp_ok, mp_ok = _split_valid(vals)
        if not (hp_ok or mp_ok):
            # 战斗画面 HUD 位置和等待画面不同：一套坐标读空就两套都试一遍（约多花 20 毫秒）
            vals = read_hp_mp(hwnd, None)
            hp_ok, mp_ok = _split_valid(vals)
        hp_pair = (vals[0], vals[1]) if hp_ok else None
        mp_pair = (vals[2], vals[3]) if mp_ok else None
    else:
        hp_pair, mp_pair = read_hp_mp_confirmed(hwnd, stage)

    if hp_pair is None and mp_pair is None:
        if not quick:
            log(f"[{label}] 血蓝读取失败（生命与魔法都没读到），本轮跳过，下一轮重读", color="yellow")
        return True, ""

    if not quick:
        hp_text = f"生命 {hp_pair[0]}/{hp_pair[1]}" if hp_pair else "生命 未读到"
        mp_text = f"魔法 {mp_pair[0]}/{mp_pair[1]}" if mp_pair else "魔法 未读到"
        log(f"[{label}] {hp_text} {mp_text}", color="white")

    unsafe = []
    if HP_SAFE_VALUE > 0 and hp_pair is not None and hp_pair[0] < HP_SAFE_VALUE:
        unsafe.append(f"生命 {hp_pair[0]}（安全值 {HP_SAFE_VALUE}）")
    if MP_SAFE_VALUE > 0 and mp_pair is not None and mp_pair[0] < MP_SAFE_VALUE:
        unsafe.append(f"魔法 {mp_pair[0]}（最低魔法 {MP_SAFE_VALUE}）")
    return (not unsafe), "；".join(unsafe)


def check_hp_mp_safe(hwnd, label) -> bool:
    """读取窗口当前生命/魔法，低于安全值时返回 False。"""
    ok, detail = safe_state(hwnd, label)
    if not ok:
        log(f"[{label}] 状态不足：{detail}", color="red")
    return ok


# ============ 走位 ============

# 走位偏移监听：等待画面里点场景会让角色走路，每点一次就把「走了几格」回调出去，
# 让上层在两次真实定位之间用「上次坐标 + 累计偏移」推算当前位置（见 set_move_listener）。
# 按线程存放：多组同时挂机时各组线程各自记自己的推算坐标，互不影响。
_move_state = threading.local()


def set_move_listener(listener) -> None:
    """注册走位偏移回调（传 None 取消），只对当前线程生效。

    回调参数为本次点击的 (dx 格, dy 格)：dx > 0 往东、dy > 0 往南。
    只有等待画面里真的点下去（落点在游戏窗口上）才会回调；战斗/结算里的点击不算走位。
    """
    _move_state.listener = listener


def _notify_move(dx, dy) -> None:
    """把一次成功的走位点击的偏移告诉监听方（本线程注册的回调）。"""
    listener = getattr(_move_state, "listener", None)
    if listener is not None and (dx or dy):
        listener(dx, dy)


def _walk_step(hwnd, direction_point, label="", gap=None) -> bool:
    """在场景内点击指定方向格点走一步；direction_point 为 None 时跳过。

    :param gap: 传了就是「连续移动」模式：点完只停 gap 秒，鼠标几乎不回弹、不停顿，
                走起来像一直按着方向键；不传按普通节奏（默认 0.5 + 1.0 秒）
    :return: True 表示真的点下去了；False 表示没点（方向为空 / 落点不在游戏窗口上）
    """
    if direction_point is None:
        return False
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, direction_point)
    if gap is None:
        clicked = click_on_window(hwnd, abs_x, abs_y, label, "走位点击")
        time.sleep(POLL_INTERVAL)
        return clicked
    return click_on_window(hwnd, abs_x, abs_y, label, "走位点击",
                           move_delay=WALK_MOVE_DELAY, click_delay=gap)


def _click_by_offset(hwnd, dx, dy, label, gap=None) -> tuple:
    """按「还需要往东 dx 格、往南 dy 格」的偏差点击方向格点走一步。

    dx > 0 表示目标在东边、需要往东走，dx < 0 往西；dy > 0 往南、dy < 0 往北。
    偏差超过 4 格时先按 4 格走（场景里最远只能一次点 4 格）。
    每点成功一次就把实际走的方向格数回调给走位监听（推算坐标用）。

    :return: 本次真正点下去的偏移 (东向格数, 南向格数)；没点成返回 (0, 0)
    """
    east_points = (coordinates.EAST_ONE, coordinates.EAST_TWO,
                   coordinates.EAST_THREE, coordinates.EAST_FOUR)
    west_points = (coordinates.WEST_ONE, coordinates.WEST_TWO,
                   coordinates.WEST_TRHEE, coordinates.WEST_FOUR)
    north_points = (coordinates.NORTH_ONE, coordinates.NORTH_TWO,
                    coordinates.NORTH_THREE, coordinates.NORTH_FOUR)
    south_points = (coordinates.SOUTH_ONE, coordinates.SOUTH_TWO,
                    coordinates.SOUTH_THREE, coordinates.SOUTH_FOUR)
    most = len(east_points)      # 一次最多走 4 格
    moved_east = moved_south = 0

    if dx > 0:      # 目标在东边，往东走
        step = min(dx, most)
        if _walk_step(hwnd, east_points[step - 1], label, gap):
            moved_east = step
    elif dx < 0:    # 目标在西边，往西走
        step = min(-dx, most)
        if _walk_step(hwnd, west_points[step - 1], label, gap):
            moved_east = -step

    if dy > 0:      # 目标在南边，往南走
        step = min(dy, most)
        if _walk_step(hwnd, south_points[step - 1], label, gap):
            moved_south = step
    elif dy < 0:    # 目标在北边，往北走
        step = min(-dy, most)
        if _walk_step(hwnd, north_points[step - 1], label, gap):
            moved_south = -step

    if moved_east or moved_south:
        _notify_move(moved_east, moved_south)
    return moved_east, moved_south


def walk_back_to_center(hwnd, label, stop_event, pause_event=None) -> None:
    """偏离中心点范围后，按坐标偏差选择方向点击格点，逐步走回中心点附近。

    坐标只在等待画面读取：走一步后若已进入战斗/结算画面，则结束本次归位并交回主循环
    按阶段调度，不在战斗/结算界面读取坐标（该界面无坐标 HUD）。
    """
    cx, cy = CENTER_POSITION

    if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
        return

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

        if not yield_scene_lock(stop_event, label, "归位走位"):
            return
        # 只点四个方向的角：中间随时可能被结算弹窗挡住
        _walk_heading_step(hwnd, -dx, -dy, label)

    log(f"[{label}] 归位步数已达上限，请确认人物位置", color="yellow")


def walk_to_center_by_estimate(hwnd, loc, label, stop_event, pause_event=None) -> tuple:
    """已知（推算的）当前坐标时按偏差点击走回中心点，全程不读坐标。

    坐标 HUD 只在等待画面才读得到，而两次重新定位之间要连着打，所以用
    「上次真实坐标 + 每次走位点击走了几格」推算位置，直接朝中心点点击走回来。

    :param loc: 推算的当前坐标 (东, 南)
    :return: (结果, 走位后的推算坐标)，结果为 arrived / stopped / paused / left / limits
    """
    cx, cy = CENTER_POSITION
    east, south = int(loc[0]), int(loc[1])

    # 开走前先确认结算画面彻底消失（弹窗还在时点下去等于把结算点掉）
    if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
        return "left", (east, south)

    for _ in range(ESTIMATE_WALK_ROUNDS):
        if stop_event.is_set():
            return "stopped", (east, south)
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次归位", color="white")
            return "paused", (east, south)
        if not _still_clickable(hwnd):
            log(f"[{label}] 已离开等待画面，暂停本次归位，交由主循环处理", color="white")
            return "left", (east, south)
        if not is_out_of_center(east, south):
            log(f"[{label}] 已回到中心点附近（推算 东 {east} 南 {south}）", color="green")
            return "arrived", (east, south)

        # 每次只走一格：走一格是一次确定位移，遇敌打断也不会让推算坐标跑偏
        if not yield_scene_lock(stop_event, label, "归位走位"):
            return "stopped", (east, south)
        moved_east, moved_south = _walk_heading_step(
            hwnd, (cx > east) - (cx < east), (cy > south) - (cy < south), label)
        if not (moved_east or moved_south):
            # 落点不在游戏窗口上（被遮挡），这一轮不走了，下一轮重新判定
            return "left", (east, south)
        east += moved_east
        south += moved_south
        log(f"[{label}] 按推算坐标走回中心点：东 {east} 南 {south}"
            f"（目标 东 {cx} 南 {cy}）", color="green")

    log(f"[{label}] 推算归位已达上限（东 {east} 南 {south}），下一次重新定位时校正", color="yellow")
    return "limits", (east, south)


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


def can_click_scene(hwnd) -> bool:
    """场景里现在还能不能点（给上层在连续点击前自查用）。"""
    return _still_clickable(hwnd)


def wait_settle_cleared(hwnd, label, stop_event, pause_event=None, timeout=None) -> bool:
    """走位前确认画面已经彻底离开结算画面。

    结算弹窗半透明地压在画面正中间，走位要点的格点全在中间，弹窗还没散干净时点下去
    等于把结算「点掉」——偶尔一次没事，点多了容易被系统判定异常导致掉线。
    所以每次走位开走前先等它消失：回到等待画面才算过关；等成战斗画面（这一格已经进了
    下一场）或等超时都返回 False，让调用方本轮直接放弃走位、交回主循环按阶段处理。

    :return: True 表示可以放心走位（画面已经在等待画面）；False 表示这次先别走
    """
    limit = SETTLE_CLEAR_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + limit
    while True:
        stage = detect_stage(hwnd, update_state=False)
        if stage == STAGE_WAITING:
            return True
        if stage == STAGE_BATTLE:
            log(f"[{label}] 走位前发现已经进入战斗画面，本次不走位", color="white")
            return False
        if stop_event.is_set() or (pause_event is not None and pause_event.is_set()):
            return False
        if time.time() >= deadline:
            log(f"[{label}] 结算画面还没消失，本次先不走位（点中间会点到结算）", color="yellow")
            return False
        time.sleep(SWITCH_FAST_POLL)


def _walk_heading_step(hwnd, dx, dy, label) -> tuple:
    """朝 (dx, dy) 所指的方向点一次「画面四周的方向点」，走一格。

    走位的落点只用 BATTLE_END_HEADING 的四个角（东/南/西/北），绝不用画面中间的格点：
    中间随时可能被结算弹窗挡住，点上去等于把结算点掉（容易被判定异常掉线）。
    两个轴都有偏差时先走格数更多的那个轴（和结算画面走一格的口径一致）。

    :return: 本次走的方向 (东向格数, 南向格数)，只会是 ±1/0；没点成返回 (0, 0)
    """
    if not dx and not dy:
        return 0, 0
    if abs(dx) >= abs(dy):
        step_east, step_south = (1 if dx > 0 else -1), 0
    else:
        step_east, step_south = 0, (1 if dy > 0 else -1)
    if not click_battle_end_heading(hwnd, step_east, step_south, label,
                                    desc="走位点击", by_message=False, jitter=0):
        return 0, 0
    _notify_move(step_east, step_south)
    return step_east, step_south


def walk_shake_path(hwnd, points, label, stop_event, pause_event=None,
                    progress=None, start_index=0, start_loc=None) -> str:
    """按抖动路线点逐点走过去（连续点击，不停顿，看起来像人一路小走）。

    路线点是「一轮开始时生成好的一条」，这里严格按它走，不重新生成；
    中途遇敌被打断就记下走到第几个点（progress["index"]），下次从那个点接着走。

    每个点、每一次点击之前都先先确认还在等待画面：战斗/结算画面里点击毫无作用，
    只会让鼠标在屏幕上乱跳，所以一旦离开等待画面立刻收手交回主循环。

    坐标只在等待画面读得到：读不到（刚跳过结算画面等）不算出错，直接用
    「上次定位 + 已走格数」的推算值继续走，读到的时候顺手校准。

    :param progress: 可选 dict，回传最后坐标 progress["loc"]、已走到的点序号 progress["index"]
    :param start_index: 从路线里的第几个点之后接着走（被打断后续走用）
    :param start_loc: 推算的起始坐标；坐标暂时读不到时用它起步
    :return: arrived / left / failed / paused / stop
    """
    if not points:
        return "arrived"
    if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
        return "left"
    loc = get_location(hwnd)
    if loc is None:
        if start_loc is None:
            log(f"[{label}] 抖动走位读不到坐标，也没有推算坐标可用，本次放弃", color="yellow")
            return "failed"
        east, south = int(start_loc[0]), int(start_loc[1])
    else:
        east, south = loc
    if progress is not None:
        progress["loc"] = (east, south)
        progress["index"] = max(0, min(start_index, len(points)))

    # 人物可能已经越过前面的点了：结算画面的方向点会顺着路线把它往前带一格，
    # 而点序号还停在原处。这时若为了回到旧点去点，方向正好相反（往东一格、往西一格
    # 原地来回晃），所以先按「主方向有没有走过头」把已经过去的点跳掉。
    if len(points) >= 2:
        main = 0 if abs(points[-1][0] - points[0][0]) >= abs(points[-1][1] - points[0][1]) else 1
        forward = 1 if points[-1][main] > points[0][main] else -1
        here_main = (east, south)[main]
        while start_index < len(points) and (points[start_index][main] - here_main) * forward <= 0:
            start_index += 1
        if progress is not None:
            progress["index"] = start_index
        if start_index >= len(points):
            # 已经走到（或走过）这一段的终点：这一段算走完
            return "arrived"

    for index, (target_east, target_south) in enumerate(points, 1):
        if index <= start_index:
            continue
        if index > 1 and index % ROUTE_SHAKE_CALIBRATE_EVERY == 1:
            if detect_stage(hwnd) != STAGE_WAITING:
                log(f"[{label}] 抖动走位中已离开等待画面，立刻停手交回主循环", color="white")
                return "left"
            fresh = _read_loc_once(hwnd)
            if fresh is not None:
                # 读到了就校准；读不到（刚跳过结算画面）不算错，继续按推算走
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
                if not yield_scene_lock(stop_event, label, "抖动走位"):
                    return "stop"
                moved_east, moved_south = _walk_heading_step(hwnd, axis_dx, axis_dy, label)
                if not (moved_east or moved_south):
                    log(f"[{label}] 抖动走位落点不在游戏窗口上，本轮收手", color="yellow")
                    return "left"
                east += moved_east
                south += moved_south
                if progress is not None:
                    progress["loc"] = (east, south)
        if progress is not None:
            progress["index"] = index
    return "arrived"


def walk_to_point(hwnd, target, label, stop_event, pause_event=None, start_loc=None,
                  progress=None) -> str:
    """在当前等待画面里朝目标坐标走位（直线），返回结果标识。

    每走一步前先看一眼画面：这一步可能已经遇敌进战斗，此时立刻收手交回主循环
    （战斗/结算画面没有坐标 HUD，不能在里面读坐标），战斗结束后再从当前位置接着走。

    走位节奏按「连续移动」来（WALK_MOVE_DELAY + WALK_CLICK_GAP，约 0.2 秒一格），
    不再每走一格傻等 2.5 秒（0.5 移动 + 1.0 点后停留 + 1.0 轮询）——多窗口同时挂机时，
    每个窗口都攥着鼠标这么等，别的窗口的结算画面就要多停好几秒，整体效率被拖死。

    坐标只在等待画面读得到：读不到（刚跳过结算画面等）不算出错，直接用
    「上次定位 + 已走格数」的推算值继续走。读到的小地图坐标如果跟上次读到的一样，
    说明这一格还在走、HUD 没刷新，按推算值走（否则会重复点同一格、走过头）。

    :param start_loc: 推算的起始坐标；读不到坐标时用它起步
    :param progress: 可选 dict，回传最后坐标 progress["loc"]
    :return: "arrived" 已到达；"left" 已离开等待画面；"failed" 完全没有坐标可用；
             "paused" 被暂停；"stop" 收到停止；"limits" 步数达上限仍未到达
    """
    target_east, target_south = target
    here = None if start_loc is None else (int(start_loc[0]), int(start_loc[1]))

    # 开走前先确认结算画面彻底消失：弹窗还在画面中间时点下去等于把结算点掉
    if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
        return "left"

    # 起步先读一次真实坐标当基准（读不到就用推算值；两样都没有才算失败）
    loc = get_location(hwnd)
    if loc is not None:
        here = (int(loc[0]), int(loc[1]))
    elif here is None:
        log(f"[{label}] 坐标读取失败，暂停本次走位，下一轮再判断", color="yellow")
        return "failed"
    last_read = here
    if progress is not None:
        progress["loc"] = here

    step_no = 0
    for _ in range(ROUTE_MAX_STEPS):
        if stop_event.is_set():
            return "stop"
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次走位", color="white")
            return "paused"
        # 每一步只看两块小区域（战斗模板 + 结算标题条），比完整三态判定便宜一大半；
        # 每两步再做一次完整三态判定，过渡帧（刚进战/刚出结算）也不会被漏掉
        if not _still_clickable(hwnd):
            log(f"[{label}] 已离开等待画面，暂停本次走位，交由主循环处理", color="white")
            return "left"
        step_no += 1
        if step_no % 2 == 1 and detect_stage(hwnd) != STAGE_WAITING:
            log(f"[{label}] 已离开等待画面，暂停本次走位，交由主循环处理", color="white")
            return "left"

        # HUD 刷新过（和上次读到的不一样）就以真实坐标为准；没刷新就按推算走。
        # 这里用「读一次就算」的 read_location：get_location 认不出来会重试 3 次、
        # 白等 0.6 秒以上，而走位每步本来就有推算坐标可用，读不到直接跳过就行。
        fresh = _read_loc_once(hwnd)
        if fresh is not None and fresh != last_read:
            here = fresh
            last_read = fresh

        east, south = here
        if progress is not None:
            progress["loc"] = (east, south)
        dx, dy = target_east - east, target_south - south
        if abs(dx) <= ROUTE_REACH_TOLERANCE and abs(dy) <= ROUTE_REACH_TOLERANCE:
            log(f"[{label}] 到达路线点：东 {east} 南 {south}"
                f"（目标 东 {target_east} 南 {target_south}）", color="green")
            return "arrived"

        log(f"[{label}] 当前坐标：东 {east} 南 {south}，目标 东 {target_east} 南 {target_south}，"
            f"偏差 东 {dx} 南 {dy}", color="green")
        # 只点四个方向的角（不点画面中间）：每次一格，步步遇敌下点完就进下一场
        moved_east, moved_south = _walk_heading_step(hwnd, dx, dy, label)
        if not (moved_east or moved_south):
            log(f"[{label}] 走位落点不在游戏窗口上，本轮收手，下一轮再判断", color="yellow")
            return "left"
        if not _still_clickable(hwnd):
            # 点下去立刻进了战斗（开着步步遇敌）：想滑过去的几格只走了触发遇敌的那一格
            step_east = 0 if moved_east == 0 else (1 if moved_east > 0 else -1)
            step_south = 0 if moved_south == 0 else (1 if moved_south > 0 else -1)
            here = (east + step_east, south + step_south)
            if progress is not None:
                progress["loc"] = here
            return "left"
        here = (east + moved_east, south + moved_south)
        if progress is not None:
            progress["loc"] = here

        # 走完这格让一次位：别的组正等着把角色点进战斗就别攥着鼠标继续走
        if not yield_scene_lock(stop_event, label, "路线走位"):
            return "stop"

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


def route_key(plan=None) -> str:
    """走回方案在 teleport.script 里的名字（坎村→kannabela、砍猪→pig ...）。"""
    name = plan or WALK_BACK_PLAN
    return TELEPORT_ROUTE_NAMES.get(name, TELEPORT_ROUTE_NAME)


def teleport_route_points(plan=None, label="传送") -> list:
    """读 teleport.script 里该方案的回程坐标表；没有 / 读不出来返回空列表。

    :param plan: 走回方案名（坎村/砍猪/魔大/沙滩/石尼亚）；None 表示用当前设置
    """
    key = route_key(plan)
    try:
        return teleport_script.get_route(key)
    except (OSError, ValueError) as exc:
        log(f"[{label}] teleport.script 读不出来（{exc}），本次先按老走法走回", color="yellow")
        return []


def save_teleport_route(points, plan=None, label="传送") -> bool:
    """把一段回程经过的坐标点写进 teleport.script 里该方案那一行（同名行替换）。"""
    key = route_key(plan)
    if not points:
        return False
    try:
        path = teleport_script.save_route(key, points)
    except (OSError, ValueError) as exc:
        log(f"[{label}] 写 teleport.script 失败：{exc}", color="yellow")
        return False
    log(f"[{label}] 已把这次回程经过的 {len(points)} 个坐标点写进 "
        f"{os.path.basename(path)}（{key}），以后按这张表一个一个点走回去", color="green")
    return True


def _walk_to_point_retry(hwnd, point, label, stop_event, pause_event=None,
                         progress=None) -> str:
    """走到某个坐标点：单段步数用尽就接着走下一段（传送后可能隔几十格）。"""
    for leg in range(TELEPORT_WALK_LEGS):
        leg_progress = {}
        result = walk_to_point(hwnd, point, label, stop_event, pause_event,
                               progress=leg_progress)
        if progress is not None and leg_progress.get("loc") is not None:
            progress["loc"] = leg_progress["loc"]
        if result != "limits":
            return result
        if leg < TELEPORT_WALK_LEGS - 1:
            log(f"[{label}] 走向 东 {point[0]} 南 {point[1]} 步数用尽仍未到，接着走下一段",
                color="white")
    return "limits"


def walk_back_waypoints(hwnd, points, label, stop_event, pause_event=None,
                        progress=None) -> str:
    """按 teleport.script 记录的坐标点，一个一个走过去。

    每到一个点再走下一个；路上一步走出等待画面（遇敌进战斗）就按约定视为本次回程结束，
    立刻交回挂机主循环，不跟已经进战的画面抢鼠标。

    :return: arrived / failed / paused / stop / limits（同 walk_to_point）
    """
    total = len(points)
    for index, point in enumerate(points, 1):
        if stop_event.is_set():
            return "stop"
        if pause_event is not None and pause_event.is_set():
            log(f"[{label}] 脚本已暂停，暂停本次走回", color="white")
            return "paused"
        log(f"[{label}] 回程第 {index}/{total} 个坐标点：东 {point[0]} 南 {point[1]}",
            color="green")
        result = _walk_to_point_retry(hwnd, point, label, stop_event, pause_event, progress)
        if result == "arrived":
            continue
        if result == "left":
            loc = (progress or {}).get("loc")
            where = f"东 {loc[0]} 南 {loc[1]}" if loc else "路上"
            log(f"[{label}] 走到 {where} 就进入战斗，按约定视为本次回程结束，"
                f"交回挂机循环", color="green")
            return "arrived"
        return result
    return "arrived"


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


def _record_point(record, point) -> None:
    """把回程经过的一个坐标点记到坐标表里（紧挨着的重复点只留一个）。"""
    if record is None:
        return
    point = (int(point[0]), int(point[1]))
    if not record or record[-1] != point:
        record.append(point)


def _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event=None,
                   progress=None, record=None) -> str:
    """执行走回方案里的一段：先校准坐标，再连点移动，到点后再校准，直到达标。

    连续移动的样子更接近真人按方向键：两次点击之间只等 WALK_CLICK_GAP，
    每轮最多连点 WALK_BURST_CLICKS 下（每下最多 4 格）再重新读一次坐标校准，
    所以既不会每走几步停一下，也不会被挡路/偏移带偏。

    :param progress: 可选 dict，用来回传最后一次读到的坐标（progress["loc"]），
                     供调用方判断“在村口遇敌”算不算走回完成
    :param record: 可选 list，把这一路走过的坐标点按顺序记进来（写了 teleport.script 以后照它走）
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
        _record_point(record, loc)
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
            if not yield_scene_lock(stop_event, label, "走回走位"):
                return "stop"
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
            _record_point(record, (east_est, south_est))

    log(f"[{label}] 本段（{kind}）校准 {WALK_BACK_LEG_ROUNDS} 轮仍未达标，本轮先放弃", color="yellow")
    return "limits"


def walk_back_by_plan(hwnd, origin, label, stop_event, pause_event=None, plan=None,
                      progress=None) -> str:
    """被随机传送后，按选定的方案（坎村/魔大/砍猪/沙滩/石尼亚）走回原位置。

    每个方案都读 teleport.script 里自己那一行坐标表：
        坎村 → kannabela、砍猪 → pig、魔大 → magic_university、沙滩 → beach、石尼亚 → shiniya
    按表里的点一个一个走过去，走完最后一个点如果离原位置还远，再走回原位置；
    表是空的就按老走法（坎村：对齐东 45 → 对齐南 59 → 一路往西出门 → 回原位置；
    其余方案：先东西对齐 → 再南北对齐 → 走回原位置）走一趟，并把这一路经过的坐标点
    记下来写进 teleport.script 里对应的那一行，下次起就照表走。

    本路线上只要一步走出一场战斗（画面离开等待画面），就认为「走回任务已完成」，
    立刻返回 arrived 交回挂机主循环，不再保留目标重复走：
    常见的挂机点遇敌就会进战，继续硬走只会和已进战的画面抢鼠标。

    :param progress: 可选 dict，回传最后一次读到的坐标（progress["loc"]），
                     调用方据此把坐标基准更新到“实际所在位置”，避免误判成又传送了一次
    :return: arrived / failed / paused / stop / limits
    """
    name = plan or WALK_BACK_PLAN
    points = teleport_route_points(name, label=label)
    # 走位前先确认彻底离开结算画面：结算弹窗还没散时点下去等于把结算点掉，容易掉线
    if points:
        if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
            return "left"
        log(f"[{label}] 走回方案「{name}」：按 teleport.script 里 {route_key(name)} 记录的 "
            f"{len(points)} 个坐标点一个个走回去", color="green")
        result = walk_back_waypoints(hwnd, points, label, stop_event, pause_event, progress)
        if result != "arrived":
            return result
        last = points[-1]
        if origin is not None and coord_distance(last, origin) > WALK_BACK_TOLERANCE:
            log(f"[{label}] 坐标点走完，最后再走回原位置 东 {origin[0]} 南 {origin[1]}",
                color="green")
            result = _walk_to_point_retry(hwnd, origin, label, stop_event, pause_event,
                                          progress)
            if result == "left":
                result = "arrived"
        return result
    log(f"[{label}] teleport.script 里还没有「{route_key(name)}」的坐标点，"
        f"先按老走法走回，并把经过的坐标点记录下来", color="yellow")

    steps = walk_back_route(name)
    if not wait_settle_cleared(hwnd, label, stop_event, pause_event):
        return "left"
    log(f"[{label}] 走回方案「{name}」：{_route_text(steps, origin)}", color="green")
    # 还没有坐标表：这一趟边走边记，走完写进 teleport.script 里该方案那一行
    record = []
    finished = False
    for index, (kind, value) in enumerate(steps, 1):
        leg_progress = {}
        result = _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event,
                                leg_progress, record=record)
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
                finished = True
            else:
                # 半路进战：这段只走到一半，记下来的坐标不构成完整回程，不写进文件
                log(f"[{label}] 走到 {where} 就进入战斗，按约定视为本次回程结束，"
                    f"交回挂机循环", color="green")
            break
        if result in ("paused", "stop"):
            return result
        log(f"[{label}] 走回方案第 {index}/{len(steps)} 段（{kind}）本轮回程中断：{result}", color="yellow")
        return result
    else:
        finished = True
        loc = get_location(hwnd)
        if loc is not None:
            if progress is not None:
                progress["loc"] = loc
            _record_point(record, loc)
            log(f"[{label}] 走回方案「{name}」全部完成，当前坐标：东 {loc[0]} 南 {loc[1]}",
                color="green")
    if finished and record:
        save_teleport_route(record, plan=name, label=label)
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
    """被系统传送走后，走回坎村门口。

    有 teleport.script 的 `kannabela` 坐标表就按表里的点一个一个走过去；
    还没有坐标表就按老三段走法（对齐东 45 → 对齐南 59 → 一路往西到东 < 30 出门）
    走一趟，并把经过的坐标点记下来写进 teleport.script。
    到村口一进战斗即视为回村完成。
    """
    points = teleport_route_points("坎村", label=label)
    if points:
        log(f"[{label}] 回村：按 teleport.script 里 kannabela 记录的 {len(points)} 个坐标点"
            f"一个个走回村口", color="green")
        result = walk_back_waypoints(hwnd, points, label, stop_event, pause_event)
        if result == "arrived":
            log(f"[{label}] 已按坐标表回到坎村门口", color="green")
        elif result not in ("paused", "stop"):
            log(f"[{label}] 回村中断（{result}），交回主循环按阶段调度", color="yellow")
        return

    log(f"[{label}] teleport.script 里还没有「{route_key('坎村')}」的坐标点，"
        f"先按老走法回村口，并把经过的坐标点记录下来", color="yellow")
    steps = (("align_east", VILLAGE_TARGET_EAST),
             ("align_south", VILLAGE_TARGET_SOUTH),
             ("until_east_lt", VILLAGE_DOOR_EAST))
    origin = (VILLAGE_TARGET_EAST, VILLAGE_TARGET_SOUTH)
    record = []
    for kind, value in steps:
        result = _walk_back_leg(hwnd, kind, value, origin, label, stop_event, pause_event,
                                record=record)
        if result == "arrived":
            continue
        if result in ("paused", "stop"):
            return
        if result == "left":
            # 走出村口那一步就进战：到这里已经算回到门口，坐标表可以保存
            loc = record[-1] if record else None
            if loc is not None and loc[0] <= VILLAGE_DOOR_EAST:
                save_teleport_route(record, plan="坎村", label=label)
            else:
                log(f"[{label}] 回村路上进战，本次回程未走完，坐标点先不写进文件", color="white")
            return
        log(f"[{label}] 回村中断（{result}），交回主循环按阶段调度", color="yellow")
        return
    loc = get_location(hwnd)
    if loc is not None:
        _record_point(record, loc)
    log(f"[{label}] 已走出门口，回到坎村门口", color="green")
    save_teleport_route(record, plan="坎村", label=label)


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
    # 点完就走：0.5 秒左右就进战斗，等待交给调用方的 wait_for_stage
    return click_on_window(hwnd, abs_x, abs_y, label, "点击遇敌",
                           move_delay=CLICK_FAST_MOVE, click_delay=CLICK_FAST_AFTER)


def click_center(hwnd, label, desc="点击中心点") -> bool:
    """点击人物脚下中心点（结算画面点它可以立刻结束结算）。"""
    rect = get_window_rect(hwnd)
    abs_x, abs_y = to_absolute(rect, coordinates.CENTER)
    return click_on_window(hwnd, abs_x, abs_y, label, desc,
                           move_delay=CLICK_FAST_MOVE, click_delay=CLICK_FAST_AFTER)


def click_encounter_step(hwnd, dx: int, dy: int, label, desc="点击遇敌") -> bool:
    """朝 (dx, dy) 方向点「画面四周的方向点」触发遇敌。

    只点 BATTLE_END_HEADING 那四个角之一（东 (577,74) / 南 (481,385) / 西 (160,385) /
    北 (32,100)）：四个角都在结算弹窗之外，画面中间那些格点（EAST_ONE…SOUTH_FOUR 一带）
    万一下手时结算弹窗还没散掉，就会正好点在弹窗上、把结算「点掉了」，点多了容易被
    系统判定异常导致掉线。四个角任何情况下都点在弹窗外面，安全。
    游戏里开着「步步遇敌」：点一下只走一格就进战斗，所以实际位移只算
    ENCOUNTER_WALK_CELLS 格，推算坐标按这个记账。

    :return: True 表示已点击；False 表示方向无效或落点不在游戏窗口上
    """
    sign_east = 0 if dx == 0 else (1 if dx > 0 else -1)
    sign_south = 0 if dy == 0 else (1 if dy > 0 else -1)
    point = BATTLE_END_HEADING.get((sign_east, sign_south))
    if point is None:
        return False
    log(f"[{label}] 等待画面，点{heading_name(dx, dy)}侧方向点 {point} 遇敌", color="green")
    # 点完就走（不等 1 秒）：0.5 秒左右就进战斗，等待交给调用方的 wait_for_stage
    if not click_battle_end_heading(hwnd, dx, dy, label, desc=desc, by_message=False, jitter=0):
        return False
    cells = max(0, int(ENCOUNTER_WALK_CELLS))
    _notify_move(sign_east * cells, sign_south * cells)
    return True


_POST_CLICK_WARNED = False
_FOREGROUND_WARNED = set()


def post_click_window(hwnd, rel_point, label="", desc="投递点击", hold=None) -> bool:
    """不移动光标，把一次左键点击直接投递给游戏窗口自己的消息循环。

    为什么还要这条路：真实光标点击要先抢前台，点下去的第一下经常被系统当成
    「激活窗口」吃掉（多个游戏窗口同时挂机、互相抢前台时尤其明显），表现就是
    鼠标移到位了却没有点下去。把 WM_LBUTTONDOWN / WM_LBUTTONUP 直接投递给它，
    它自己按客户区坐标处理即可，既不怕被盖住也不抢用户的鼠标。

    注意：游戏若以管理员身份运行，普通权限的 Python 会被系统拒绝投递
    （"拒绝访问"），这时返回 False，由调用方改用真实光标点击。

    :param rel_point: 窗口相对坐标（与 coordinates 里定义的口径一致）
    :param hold: 按下到松开的间隔秒数，默认 CLICK_HOLD
    :return: True 表示消息已投递（是否真的生效由调用方看画面判定）
    """
    left, top, _right, _bottom = get_window_rect(hwnd)
    client_x0, client_y0 = win32gui.ClientToScreen(hwnd, (0, 0))
    client_x = left + int(rel_point[0]) - client_x0
    client_y = top + int(rel_point[1]) - client_y0
    if client_x < 0 or client_y < 0:
        log(f"[{label}] {desc} 的落点不在客户区（{client_x},{client_y}），本次跳过", color="yellow")
        return False
    pos = ((client_y & 0xFFFF) << 16) | (client_x & 0xFFFF)
    wait = CLICK_HOLD if hold is None else max(0.0, float(hold))
    try:
        win32gui.PostMessage(hwnd, 0x0200, 0, pos)          # WM_MOUSEMOVE
        win32gui.PostMessage(hwnd, 0x0201, 1, pos)          # WM_LBUTTONDOWN（MK_LBUTTON）
        time.sleep(wait)
        win32gui.PostMessage(hwnd, 0x0202, 0, pos)          # WM_LBUTTONUP
    except Exception as exc:                                # 窗口句柄失效等
        _warn_post_click_once(label, desc, exc)
        return False
    return True


def _warn_post_click_once(label, desc, exc) -> None:
    """投递点击被系统拦下只提示一次：游戏以管理员身份运行时必然拦，逐场提示会刷屏。"""
    global _POST_CLICK_WARNED
    if _POST_CLICK_WARNED:
        return
    _POST_CLICK_WARNED = True
    log(f"[{label}] {desc} 投递点击被系统拦下（{exc}），本工程改用移动光标点击",
        color="yellow")


def heading_name(dx: int, dy: int) -> str:
    """把 (东向格数, 南向格数) 说成「东 / 南 / 西 / 北」，日志用。"""
    sign_east = 0 if dx == 0 else (1 if dx > 0 else -1)
    sign_south = 0 if dy == 0 else (1 if dy > 0 else -1)
    return {(1, 0): "东", (-1, 0): "西", (0, 1): "南", (0, -1): "北"}.get(
        (sign_east, sign_south), "原地")


def click_battle_end_heading(hwnd, dx: int, dy: int, label, desc="结算画面走一格",
                             by_message=False, jitter=0) -> bool:
    """结算画面里点「画面四周没被挡住的角落」，让角色朝该方向走一格。

    结算画面只是一个半透明的弹窗，压在屏幕正中间；四周露出来的场景照样能点，
    于是点对应的方向点就等于在场上走一格 —— 因为游戏开着「步步遇敌」，这一格走完
    立刻进下一场战斗，中间根本不需要回到等待画面。
    dx、dy 只能有一个非 0，取值 ±1（dx>0 往东、dy>0 往南）。

    这里只负责「点下去」，不记走位偏移：点完是否真的走了一格由调用方看画面判定
    （点完还停在结算画面就说明这一下没生效，不能把坐标算进去）。

    :param by_message: True 把点击消息投递给游戏窗口（本客户端实测不作反应，只留在诊断里用）；
                       False 用真实光标点击（正式流程一律走这条）
    :param jitter: 落点随机偏移的像素上限。重试时蹭开几个像素，
                   万一正好点在树、石头这类走不过去的地块上，旁边一点就能走了
    :return: True 表示已点击；False 表示方向无效或落点不在游戏窗口上
    """
    sign_east = 0 if dx == 0 else (1 if dx > 0 else -1)
    sign_south = 0 if dy == 0 else (1 if dy > 0 else -1)
    point = BATTLE_END_HEADING.get((sign_east, sign_south))
    if point is None:
        return False
    if jitter:
        point = (point[0] + random.randint(-jitter, jitter),
                 point[1] + random.randint(-jitter, jitter))
    if by_message:
        return post_click_window(hwnd, point, label, desc)
    # 点完就走（不等 1 秒）：画面约 0.5 秒就切到战斗，等待交给调用方的 wait_for_stage
    return _walk_step(hwnd, point, label, gap=CLICK_FAST_AFTER)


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
