"""定时开包丢卡：识别并丢弃普通卡与银卡；每轮固定翻页，把两页都丢一遍。

从 money_kannabela.py 抽出的丢卡能力，供 auto_fight_anywhere.py（任意编队）调用。
丢卡本身只做「丢卡 + 翻页」；叠水晶碎片（/0 回车）是独立功能（stack_shards），
按场次在进入战斗时单独执行。
底层窗口/画面能力统一走 fight_core，鼠标操作在丢卡整轮里独占场景锁，
所以丢卡期间各队挂机不会抢鼠标。
"""
import glob
import os
import threading
import time
from typing import Any

import cv2
import numpy as np
import pyautogui

import fight_core as core
import coordinates
import rectangles
from fight_core import log

# cv2 为二进制扩展，类型存根不完整，静态分析易误报；别名标注为 Any 后按实际运行处理
_cv2: Any = cv2

# ============ 定时节奏 ============
# 每隔多少秒执行一轮开包丢卡（5 分钟）
DROP_INTERVAL = 300
# 第一轮丢卡的首次延迟：脚本启动后 10 分钟才执行第一次，之后按 DROP_INTERVAL 周期执行
DROP_FIRST_INTERVAL = 600

# ============ 丢卡方案 ============
# 定时：按上面的秒数周期丢卡；指定次数：某组打满设定场数就丢这一组
DISCARD_MODE_TIMER = "timer"
DISCARD_MODE_BATTLES = "battles"
DISCARD_MODE_OPTIONS = (DISCARD_MODE_TIMER, DISCARD_MODE_BATTLES)
# 指定次数方案的默认值：每 20 场战斗丢一次
DROP_BATTLE_INTERVAL = 20

# ============ 卡片识别 ============
# 所有背包物品图标模板都放在 images/items/ 下
ITEMS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "items")
# 垃圾卡 / 空槽模板路径
SILVER_CARD_TPL_PATH = os.path.join(ITEMS_DIR, "silver_card.png")
NORMAL_CARD_TPL_PATH = os.path.join(ITEMS_DIR, "normal_card.png")
NOTHING_TPL_PATH = os.path.join(ITEMS_DIR, "nothing.png")
# 卡片/空槽模板匹配相似度下限（CCOEFF_NORMED，实测：真卡片 0.99、空槽 0.93、宝石 ≤0.50）
CARD_MATCH_THRESHOLD = 0.70
NOTHING_MATCH_THRESHOLD = 0.70
# 游戏里卡片图标的尺寸与倾角是固定的，模板按原始像素直接滑窗即可对位，
# 不能缩放到格子尺寸（那样会把 46x46 的模板压成 45x45，实测 0.99 掉到 0.86）
SLOT_MATCH_PAD = 4
# 模板分不够但形状像卡片的兜底：卡片是细长斜矩形，宝石/药水等是圆或方。
CARD_GRAY_SCORE = 0.50
CARD_SHAPE_ASPECT = 1.35
CARD_SHAPE_CIRCULARITY = 0.75
# 求格子前景用的内缩像素与“与背景色的欧氏距离”阈值
SLOT_FG_INSET = 4
SLOT_FG_DISTANCE = 45
# 背包格子的米黄底色（实测 RGB 253,247,231）
BAG_CELL_BG_RGB = (253, 247, 231)
# 单格米黄底色占比下限：背包打开时每格 >= 0.63；关闭时 <= 0.05
BAG_SLOT_CREAM_RATIO = 0.50
# 20 格里至少这么多格是米黄底，才认定背包真的打开了
BAG_OPEN_SLOT_COUNT = 15
# 单格“有物品”判据：与背景色差异超阈值的像素占比
SLOT_CONTENT_RATIO = 0.05
# 背包面板抓取区域（窗口相对坐标）
BAG_PANEL_REGION = {"left": 350, "top": 160, "right": 625, "bottom": 400}
# 丢弃落点（窗口相对坐标）与备用落点：地图会滚动，固定落点偶尔落在墙壁上导致丢不掉
DROP_POINT = (254, 120)
DROP_POINT_FALLBACKS = ((300, 150), (240, 175))
# 单个格子最多尝试丢弃几次（每次失败换一个落点）
DROP_SLOT_MAX_ATTEMPTS = 3
# 丢弃点击后等待物品落地/界面刷新的秒数
DROP_SETTLE_DELAY = 1.0
# 打不开背包或识别不到任何格子内容时的重开次数
BAG_OPEN_RETRY = 2
# 单页最多复扫几遍：丢卡后物品可能挪位，一遍扫完还有垃圾就再扫一遍确认无遗漏
BAG_SCAN_MAX_PASSES = 3
# 打开背包后等待界面刷新的秒数
BAG_OPEN_DELAY = 1.0
# 开背包前先把鼠标停到的空地（窗口相对坐标，右下角、不压任何格子）：
# 光标停在格子上时游戏会给物品加高亮/浮出的提示框，把图标盖掉，害得模板匹配认不出料理/血瓶
BAG_PARK_POINT = (610, 434)
# 挪完鼠标等它真的落下再按 Ctrl+E（鼠标是异步移动的）
BAG_PARK_DELAY = 0.25
# 单击垃圾格子后的停留秒数；拖到落点后再次点击前的停留秒数
SLOT_CLICK_DELAY = 0.5
DROP_POINT_DELAY = 0.5
# 等「结算画面自己消失、画面稳定回到等待画面」的超时（秒）
DISCARD_WAIT_TIMEOUT = 120.0
# 看到等待画面后还要再复查几次、每次间隔多久：结算弹窗是半透明的，
# 散场那一瞬也会被判成等待画面，这时开包会被弹窗盖住导致格子识别全错
SETTLE_GONE_CHECKS = 3
SETTLE_GONE_GAP = 0.6
# 等待期间画面又进了战斗/还没到等待画面时，隔多久重看一次（不算超时，接着等）
SETTLE_RECHECK_GAP = 0.5
# 丢卡被战斗打断（背包被游戏收走）后，多少秒后补丢一次（定时方案用）
DISCARD_RETRY_DELAY = 60.0
# 背包翻页点（窗口相对坐标）：右下角翻到下一页、左下角翻回第一页
BAG_PAGE_NEXT_POINT = (500, 183)
BAG_PAGE_FIRST_POINT = (480, 184)
# 每次翻页点击后等待界面刷新的秒数
BAG_PAGE_TURN_DELAY = 0.6
# 输入 /0 回车后等多久再继续（等水晶/魔石碎片叠好、界面刷新）；只给自动叠碎片用
STACK_MERGE_DELAY = 1.0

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

# ============ 自动吃料理 / 喝血瓶 ============
# 背包里的料理/血瓶靠图标模板识别：images/items/food_*.png、images/items/potion_*.png。
# 同一类有多个品种时，把截图都按 food_xxx_1.png / potion_xxx_1.png … 放进去即可。
ITEM_FOOD_GLOB = "food_*.png"
ITEM_POTION_GLOB = "potion_*.png"
# 图标模板匹配相似度下限（图标是固定像素、不缩放，实测同类物品能到 0.9 以上）
ITEM_MATCH_THRESHOLD = 0.80
# 双击物品使用后等待血魔刷新 / 背包动画的秒数
ITEM_USE_DELAY = 1.2
# 双击料理/血瓶后的三层界面：
#   1) 成员列表（本人第一行，其余按队伍顺序）——等它弹出来
#   2) 选完成员后的「人 / 宠物」小框——点「人」
#   3) 点完人后等物品生效、血魔刷新
ITEM_MEMBER_DELAY = 1.0
ITEM_ANSWER_DELAY = 0.8
ITEM_DONE_DELAY = 1.2
# 成员列表的 5 行坐标（窗口相对），顺序就是显示顺序：本人、队友 1~4
ITEM_MEMBER_POINTS = (coordinates.HEAL_FIRST_PLAYER, coordinates.HEAL_SECOND_PLAYER,
                      coordinates.HEAL_THIRD_PLAYER, coordinates.HEAL_FOURTH_PLAYER,
                      coordinates.HEAL_FIFTH_PLAYER)
# 「人 / 宠物」框里选「人」的位置
ITEM_PICK_PERSON_POINT = coordinates.WOUND_PLAYER_HIMSELF
# 血瓶喝完复查生命还没到安全线就再喝一口，最多几口（防止一直补不上时无限吃）
ITEM_USE_MAX_ROUNDS = 4
# 补料理/血瓶前等结算画面自己消失的最长秒数（结算弹窗约 20 秒自动消失；
# 这里不给 120 秒：补血是别的组也在等的时刻，不能长时间占着场景操作权）
ITEM_SETTLE_WAIT_TIMEOUT = 25.0
# 开包前要求「连续几次都是等待画面」才算画面停稳：结算弹窗是半透明淡出的，
# 刚切回等待画面的头一两秒它还压在背包格子上，这时开包会认不出格子（实测反复开关背包）
ITEM_READY_CHECKS = 6
ITEM_READY_GAP = 0.5
ITEM_READY_TIMEOUT = 30.0
# 背包面板上「钱包 / 整理」两个页签的图标模板：识别背包开没开用的第二条判据。
# 只靠 20 格米黄底会漏判——背包被料理/血瓶装满时格子底色只剩 6%，包明明开着也被当成没开，
# 脚本于是再按一次 Ctrl+E 把它关掉，就成了用户看到的「反复打开又关闭背包」。
# 页签是固定 UI，跟包里装了什么无关。实测：真背包 1.00、等待画面 0.22、大地图 0.10
BAG_MARK_TPL_PATH = os.path.join(ITEMS_DIR, "bag_tabs.png")
BAG_MARK_SEARCH_REGION = {"left": 320, "top": 135, "right": 600, "bottom": 235}
BAG_MARK_THRESHOLD = 0.65
# 按完 Ctrl+E 之后，等背包真正画出来（或真正收回去）的最长秒数。
# 开包/收包都有动画，原来按完只等 1.0 秒就查一次，动画没画完就当成没开
BAG_OPEN_VERIFY_TIMEOUT = 3.0
BAG_CLOSE_VERIFY_TIMEOUT = 2.5
BAG_VERIFY_GAP = 0.25
# 按过 Ctrl+E 却没能确认背包状态时，隔多久才允许再按一下（Ctrl+E 是开关，
# 状态不明时连按会把刚打开的包关掉，用户看到的就是「反复打开又关闭背包」）
BAG_UNVERIFIED_GUARD = 15.0
# 记录「按了 Ctrl+E 但没确认成功」的窗口（hwnd -> 按下时刻）
_unverified_open_press: dict = {}
# 每类模板的灰度图缓存（路径 -> 灰度 ndarray），避免每次识别都重新读盘
_item_template_cache: dict = {}


def _click(x, y, move_delay: float = 0.5, click_delay: float = 1.0) -> None:
    """在指定绝对坐标点击：移动后停留 move_delay 秒，点击后停留 click_delay 秒。"""
    pyautogui.moveTo(x, y)
    time.sleep(move_delay)
    pyautogui.click(x, y)
    time.sleep(click_delay)


# ============ 背包格子识别 ============

def _slot_center(region):
    """返回格子区域中心点的窗口相对坐标。"""
    cx = (region["left"] + region["right"]) // 2
    cy = (region["top"] + region["bottom"]) // 2
    return cx, cy


def _slot_color_stats(panel_rgb, region) -> tuple:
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
    """格子与指定模板的匹配分（模板按原始像素，不缩放不旋转，四周补边容忍 1~4px 错位）。"""
    gray = core.grab_region_gray(hwnd, region)
    template = core._load_gray_template(tpl_path)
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
        rgb = core.grab_region_rgb(hwnd, region)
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
    """丢弃单个格子：单击格子中心点，再到指定落点点击一次完成丢弃。"""
    rect = core.get_window_rect(hwnd)
    slot_x, slot_y = _slot_center(region)
    slot_abs_x, slot_abs_y = core.to_absolute(rect, (slot_x, slot_y))
    # 单击垃圾格子
    pyautogui.moveTo(slot_abs_x, slot_abs_y)
    time.sleep(SLOT_CLICK_DELAY)
    pyautogui.click(slot_abs_x, slot_abs_y)
    time.sleep(SLOT_CLICK_DELAY)
    # 移动到丢弃落点，停留后再次点击完成丢弃
    drop_abs_x, drop_abs_y = core.to_absolute(rect, drop_point)
    pyautogui.moveTo(drop_abs_x, drop_abs_y)
    time.sleep(DROP_POINT_DELAY)
    pyautogui.click(drop_abs_x, drop_abs_y)
    # 落地/界面刷新需要一点时间，留足再回去校验，避免读到「已拿起」的残影
    time.sleep(DROP_SETTLE_DELAY)


def _park_mouse(hwnd) -> bool:
    """把真实鼠标挪到窗口右下角的空地，别让它压在背包格子上。

    光标停在某个格子上时，游戏会把那格物品顶起来/弹提示框，道具图标被盖住一半，
    「格子里有没有料理/血瓶」的模板匹配就会漏认甚至认错格（用户实测踩过的坑）。
    开包前统一挪到 (610, 434)：在背包面板外面，既看不到格子也不点任何东西。

    :return: True 表示鼠标确实挪过去了（窗口没了/取不到位置时返回 False，不影响后续开包）
    """
    try:
        rect = core.get_window_rect(hwnd)
    except Exception:
        return False
    if not rect:
        return False
    abs_x, abs_y = core.to_absolute(rect, BAG_PARK_POINT)
    pyautogui.moveTo(abs_x, abs_y)
    time.sleep(BAG_PARK_DELAY)
    return True


def _open_bag(hwnd) -> None:
    """前置窗口、把鼠标挪开、再按 Ctrl+E 打开背包，等待界面刷新。

    键盘是发给前台窗口的：切不到前台就不按，免得 Ctrl+E 打到别的程序上；
    调用方随后会用 _bag_looks_open 复查，没打开自然会重试/跳过。
    按之前先把鼠标挪到右下角空地：光标压在格子上会盖住物品图标，开包后的格子识别会误判。
    """
    if not core.activate_window(hwnd):
        log(f"[开包] 窗口切不到前台，这次不按 Ctrl+E（免得按到别的窗口上）", color="yellow")
        return
    time.sleep(0.5)
    _park_mouse(hwnd)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def _close_bag(hwnd) -> None:
    """前置窗口并按 Ctrl+E 关闭背包，等待界面刷新。"""
    core.activate_window(hwnd)
    time.sleep(0.5)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def stack_shards(hwnd, label="", name="") -> bool:
    """在指定窗口输入「/0 + 回车」：把背包里的水晶/魔石叠起来。

    只给「自动叠碎片」功能用（按场次触发，见 auto_fight_anywhere.Party），
    丢卡流程本身不再执行 /0。调用方负责先拿到场景操作权。

    键盘输入是打到「当前前台窗口」上的，没有指定接收方的能力，所以全程盯前台：
    窗口切不到前台、或者打字打一半前台被抢（用户动了鼠标 / 切了别的窗口）都不按回车，
    宁可这一场不叠、下一场再来，也不能把 /0 和回车敲进别的窗口（比如聊天框）。

    :return: True 表示 /0 和回车都确实敲进了这个游戏窗口
    """
    if hwnd is None:
        return False
    who = f"[{label}] {name} " if label else ""
    if not core.activate_window(hwnd):
        log(f"{who}窗口切不到前台，这次不叠碎片（免得 /0 回车敲到别的窗口上），下一场再试", color="yellow")
        return False
    time.sleep(0.3)
    if not core.window_is_foreground(hwnd):
        log(f"{who}窗口又不在前台了，这次不叠碎片，下一场再试", color="yellow")
        return False
    log(f"{who}输入 /0 回车，叠一次水晶碎片", color="white")
    pyautogui.typewrite("/0", interval=0.3)
    time.sleep(0.3)
    # 回车之前再确认一次：这 0.6 秒里焦点被抢走的话，这一下回车就敲到别人窗口上了
    if not core.window_is_foreground(hwnd):
        log(f"{who}回车前窗口丢了前台（多半有人动了鼠标或切了窗口），这次不按回车，"
            f"下一场再试", color="yellow")
        return False
    pyautogui.press("enter")
    time.sleep(STACK_MERGE_DELAY)
    return True


def _yield_for_urgent(hwnd, label, stop_event) -> bool:
    """丢卡中途让位：别的组在等「点结算进战斗」时先放开鼠标，让它点完再回来继续。

    只在已经持有场景操作权的丢卡流程里调用（每丢一格 / 每次翻页前一次，开销只是一次
    计数判断）。让位期间对方 0.2~0.5 秒就点完，比让它在外面干等自己把整包丢完快得多；
    多人分多队挂机时，这就是「丢卡不影响别的窗口」的关键。

    :return: True 表示可以继续丢卡（操作权已拿回）；False 表示收到停止信号
    """
    if stop_event.is_set():
        return False
    if not core.scene_urgent_waiting():
        return True
    log(f"[{label}] 有别的队伍等着点结算进战斗，先让出鼠标，稍后继续丢卡", color="white")
    if not core.yield_scene_lock(stop_event, label, "继续丢卡"):
        return False
    # 让位期间别的窗口被切到前台了：回来先把自己这个窗口激活，否则点击会落到别人窗口上
    core.activate_window(hwnd)
    time.sleep(0.3)
    return True


def _ensure_bag_open(hwnd, retries=None, simple=False) -> bool:
    """确认背包是打开的：已经开着就不重复按键（Ctrl+E 是开关，多按一次会关掉）。

    每次按键之后都「等背包真的画出来」再判断（BAG_OPEN_VERIFY_TIMEOUT），
    不再按完只等 1 秒瞥一眼：开包有动画，动画没画完就判定没开，随后那一下补救
    反而把刚打开的包关掉——实机里「反复开包关包」就是这么来的。

    :param retries: 重试轮数，默认 BAG_OPEN_RETRY；补第二口物品时传 0，
                    只试一次（前一瓶用完后界面还挂着框时别在这里干等半分钟）
    :param simple: 只按一次 Ctrl+E 就返回结果，不做事后「关一次再开一次」的补救。
                   自动料理/血瓶用这个模式：开包前已经等画面停稳了，一次没开成就是真没开成
    """
    if _bag_looks_open(hwnd):
        _unverified_open_press.pop(hwnd, None)
        return True
    if simple:
        # 上一次按了 Ctrl+E 却「没认出来是开还是关」：短时间内不再按第二下。
        # Ctrl+E 是开关，在状态不明时再按一下，十有八九正好把刚打开的包关掉（反复开关的来源）
        pressed_at = _unverified_open_press.get(hwnd)
        if pressed_at is not None:
            age = time.time() - pressed_at
            if age <= BAG_UNVERIFIED_GUARD:
                log(f"[开包] 上一轮按过 Ctrl+E 但没认出背包状态（{age:.0f} 秒前），"
                    f"这次先不按，等下次再试（免得把刚打开的包又关掉）", color="yellow")
                return False
            _unverified_open_press.pop(hwnd, None)
        _open_bag(hwnd)
        if _wait_bag_open(hwnd):
            _unverified_open_press.pop(hwnd, None)
            return True
        _unverified_open_press[hwnd] = time.time()
        return False
    attempts = BAG_OPEN_RETRY if retries is None else max(0, int(retries))
    for _attempt in range(attempts + 1):
        _open_bag(hwnd)
        if _wait_bag_open(hwnd):
            return True
        # 确认没开才做「关一次再开一次」：这一步只在背包确实关着时才安全（关的动作落空）
        _close_bag(hwnd)
        _open_bag(hwnd)
        if _wait_bag_open(hwnd):
            return True
    return _bag_looks_open(hwnd)


def _bag_mark_score(hwnd) -> float:
    """背包面板「钱包 / 整理」页签的模板匹配分（与包里装了什么无关）。"""
    template = core._load_gray_template(BAG_MARK_TPL_PATH)
    if template is None:
        return 0.0
    try:
        gray = core.grab_region_gray(hwnd, BAG_MARK_SEARCH_REGION)
    except Exception:            # 截图失败按「没看到」处理，下一轮再看
        return 0.0
    if gray is None or gray.shape[0] < template.shape[0] or gray.shape[1] < template.shape[1]:
        return 0.0
    return float(_cv2.matchTemplate(gray, template, _cv2.TM_CCOEFF_NORMED).max())


def _bag_cream_slots(hwnd) -> int:
    """数一数 20 格里还有多少格露着背包的米黄空格底（满包时这个数会很低）。"""
    try:
        panel_rgb = core.grab_region_rgb(hwnd, BAG_PANEL_REGION)
    except Exception:            # 窗口没了/截图失败：按「一格都没有」处理，交给页签判据
        return 0
    cream_slots = 0
    for slot_name in BAG_SLOT_NAMES:
        cream, _ = _slot_color_stats(panel_rgb, getattr(rectangles, slot_name))
        if cream >= BAG_SLOT_CREAM_RATIO:
            cream_slots += 1
    return cream_slots


def _bag_looks_open(hwnd) -> bool:
    """确认背包界面确实已显示，两条判据任一成立即可。

    1) 20 格里大部分还是米黄空格底：空包、半空包时最快最稳；
    2) 「钱包 / 整理」页签模板匹配上：背包被料理/血瓶/水晶装满时，格子底色被图标盖掉
       （实测米黄只剩 6%），只有这条判据还认得出包是开的。
    """
    if _bag_cream_slots(hwnd) >= BAG_OPEN_SLOT_COUNT:
        return True
    return _bag_mark_score(hwnd) >= BAG_MARK_THRESHOLD


def _wait_bag_open(hwnd, timeout=None) -> bool:
    """按完 Ctrl+E 之后等背包画出来：这段时间内看到了就算开成。"""
    limit = BAG_OPEN_VERIFY_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + limit
    while True:
        if _bag_looks_open(hwnd):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(BAG_VERIFY_GAP)


def _wait_bag_closed(hwnd, timeout=None) -> bool:
    """按完 Ctrl+E 之后等背包收回去：收包动画没散完就再按一次，会把包又打开。"""
    limit = BAG_CLOSE_VERIFY_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + limit
    while True:
        if not _bag_looks_open(hwnd):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(BAG_VERIFY_GAP)


def _page_full_of_other_items(hwnd) -> bool:
    """当前背包页是否 20 格都被非卡片物品（水晶、魔石等）占满：没有空格、也没有可丢的卡。"""
    panel_rgb = core.grab_region_rgb(hwnd, BAG_PANEL_REGION)
    for slot_name in BAG_SLOT_NAMES:
        cream, content = _slot_color_stats(panel_rgb, getattr(rectangles, slot_name))
        if cream < BAG_SLOT_CREAM_RATIO:
            return False
        if content < SLOT_CONTENT_RATIO:
            return False
    return True


class BagLost(RuntimeError):
    """丢卡途中背包被游戏收走（多半是怪物贴上来开战、画面被切走）。

    背包一旦不在，原来那套「窗口相对坐标」就全落在游戏世界上了：点格子变成点地面、
    角色走过去遇敌，于是出现「刚打开背包就点屏幕进战斗、一格卡都没丢」。
    所以只要发现背包不在了，本轮立刻停手，一个坐标都不再点。
    """


# 最近一次 discard_window 是否因为背包被收走而中途放弃（discard_round 汇总给调度层去补丢）
_bag_lost_last = False
# 最近一次 discard_window 是否因为「这一场还没打完 / 结算还没散」而整轮推迟（本轮一个坐标都没点）
_deferred_last = False


def _bag_guard(hwnd, label, name, where) -> None:
    """动手之前确认背包还开着；不在了就抛 BagLost 让本轮立刻收手。

    :param where: 这一步在做什么（写进日志，如「翻到第二页之前」）
    :raises BagLost: 背包已经不在画面上
    """
    if _bag_looks_open(hwnd):
        return
    log(f"[{label}] {name} {where}发现背包已经被收走（多半是怪物开战/画面被切），"
        f"立刻停手，不再点任何坐标", color="red")
    raise BagLost(f"{name} {where}")


def _close_bag_if_open(hwnd, label, name) -> None:
    """只在背包确实开着时才按 Ctrl+E 关它：背包已经被游戏收走时再按一次反而会把它打开。"""
    if not _bag_looks_open(hwnd):
        log(f"[{label}] {name} 背包已经不在画面上了，不需要再关", color="white")
        return
    _close_bag(hwnd)
    close_retry = 0
    while not _wait_bag_closed(hwnd) and close_retry < BAG_OPEN_RETRY:
        close_retry += 1
        log(f"[{label}] {name} 关闭后背包仍在显示，第{close_retry}次重新关闭", color="yellow")
        _close_bag(hwnd)


# ============ 丢卡动作 ============

def _drop_junk_card(hwnd, region, label, name, index, page_label, stop_event) -> str:
    """丢弃一格垃圾卡并在失败时换落点重试。

    :return: "success"（已掉出/已空槽）、"gone"（该格已不是垃圾卡，视为处理完毕）、
        "failed"（多次尝试后仍是垃圾卡）
    """
    for attempt in range(1, DROP_SLOT_MAX_ATTEMPTS + 1):
        if not _yield_for_urgent(hwnd, label, stop_event):
            return "failed"
        # 点格子前再确认一次背包还开着：背包被战斗收走时，这一下会点到地面上让角色走位
        _bag_guard(hwnd, label, name, f"{page_label}第{index}格下手前")
        drop_point = DROP_POINT if attempt == 1 else DROP_POINT_FALLBACKS[(attempt - 2) % len(DROP_POINT_FALLBACKS)]
        if attempt > 1:
            log(f"[{label}] {name} {page_label}第{index}格未丢成功，换落点 {drop_point} 第{attempt}次尝试",
                color="yellow")
        _discard_slot(hwnd, region, drop_point)
        if stop_event.is_set():
            return "failed"
        # 丢弃后校验：空了算成功；已不是垃圾卡（物品挪位占走该格）也算处理完
        if _is_empty_slot(hwnd, region):
            return "success"
        if not _is_junk_slot(hwnd, region):
            return "gone"
    return "failed"


def _discard_bag_slots(hwnd, label, name, page_label, stop_event) -> tuple:
    """逐格识别并丢弃当前背包页里的垃圾卡（普通卡与银卡都丢）。

    丢完一张卡后，后面格子里的物品可能往前挪位，从前往后扫一遍容易漏掉挪到已扫过格子里的卡，
    因此一遍扫完仍识别到垃圾卡时会再复扫，直到某一遍完全识别不到垃圾卡为止。

    :return: (识别为垃圾卡的格数, 丢弃成功的格数)
    """
    junk_count = 0
    success_count = 0
    # 本轮多次尝试仍丢不掉的格子（格名 -> 格号）：复扫时不再重复折腾，留到下轮再试
    unresolved: dict = {}
    for pass_index in range(1, BAG_SCAN_MAX_PASSES + 1):
        pass_junk = 0
        pass_success = 0
        # 每一遍开扫前确认背包还在：中途进了战斗的话，后面每一格的「识别」都是对着战斗画面瞎判
        _bag_guard(hwnd, label, name, f"{page_label}第{pass_index}遍开扫前")
        for index, slot_name in enumerate(BAG_SLOT_NAMES, start=1):
            if stop_event.is_set():
                return junk_count + pass_junk, success_count + pass_success
            if slot_name in unresolved:
                continue
            # 每看一格前先看一眼有没有别的组急着点结算（有就让位，回来再看这一格）
            if not _yield_for_urgent(hwnd, label, stop_event):
                return junk_count + pass_junk, success_count + pass_success
            region = getattr(rectangles, slot_name)
            reason = _junk_reason(hwnd, region)
            if reason is None:
                continue
            pass_junk += 1
            log(f"[{label}] {name} {page_label}第{index}格识别为垃圾卡（{reason}），准备丢弃", color="yellow")
            result = _drop_junk_card(hwnd, region, label, name, index, page_label, stop_event)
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


def _flip_bag_pages(hwnd, label, name, stop_event=None) -> None:
    """背包翻页：点击下一页 -> 点击第一页 -> 再次点击下一页，最终停留在第二页。

    三步走是为了让背包先刷到第二页、再刷回第一页、最后再回到第二页，
    确保第二页格子内容已完整刷新，便于随后在该页做一次丢卡。
    """
    rect = core.get_window_rect(hwnd)
    steps = (
        ("翻到下一页", BAG_PAGE_NEXT_POINT),
        ("翻回第一页", BAG_PAGE_FIRST_POINT),
        ("再翻到下一页", BAG_PAGE_NEXT_POINT),
    )
    for step_desc, point in steps:
        if stop_event is not None and not _yield_for_urgent(hwnd, label, stop_event):
            return
        # 点页码按钮也等于在背包面板上点一下：背包不在时这一下就点到地面了
        _bag_guard(hwnd, label, name, f"「{step_desc}」之前")
        abs_x, abs_y = core.to_absolute(rect, point)
        log(f"[{label}] {name} 背包翻页：{step_desc} ({point[0]}, {point[1]})", color="white")
        _click(abs_x, abs_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)


def _wait_settle_gone(hwnd, label, name, stop_event, timeout=None) -> bool:
    """等这场战斗的结算画面自己消失、画面稳定回到等待画面（不点任何东西）。

    结算弹窗是半透明压在画面正中的：它还没散就 Ctrl+E 开背包，背包格子被弹窗盖住，
    识别会把空格/垃圾卡判错（偶发「丢错格 / 整页没卡」）。所以丢卡前先等它到时间自己消失，
    并且连续复查几次都是纯等待画面才算过关。

    :return: True 表示画面已稳定在等待画面，可以开包；False 表示超时/收到停止信号
    """
    limit = DISCARD_WAIT_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + limit
    told_waiting_settle = False
    told_battle = False
    while not stop_event.is_set() and time.time() < deadline:
        remain = max(0.05, deadline - time.time())
        stage = core.wait_for_stage(hwnd, (core.STAGE_WAITING,), stop_event,
                                   timeout=remain)
        if stop_event.is_set():
            return False
        if stage != core.STAGE_WAITING:
            # 又开打了 / 结算还没走完：不点任何东西，等它自己走完再从头确认（不算超时，接着等）
            if not told_battle:
                told_battle = True
                log(f"[{label}] {name} 画面还没回到等待画面（这一场还在打或结算没收完），"
                    f"继续等它自己走完", color="white")
            if not core.wait_seconds(SETTLE_RECHECK_GAP, stop_event):
                return False
            continue
        # 刚切回等待画面时结算弹窗可能还在淡出：隔一会儿复查，连续几次都干净才算过
        stable = True
        for _ in range(SETTLE_GONE_CHECKS):
            if not core.wait_seconds(SETTLE_GONE_GAP, stop_event):
                return False
            if core.detect_stage(hwnd, update_state=False) != core.STAGE_WAITING:
                stable = False
                break
        if stable:
            return True
        if not told_waiting_settle:
            told_waiting_settle = True
            log(f"[{label}] {name} 结算画面还没散干净（这时开包会被弹窗遮住），继续等它自己消失",
                color="white")
    if stop_event.is_set():
        return False
    log(f"[{label}] {name} 等了 {int(limit)} 秒结算画面仍没消失，本轮不丢卡", color="yellow")
    return False


def discard_window(hwnd, label, name, with_page_turn: bool = False, stop_event=None) -> tuple:
    """对单个窗口执行一轮开包丢卡：等结算画面消失 -> 开包 -> 逐格识别丢弃 -> 关包。

    只做「丢卡 + 翻页」两件事，不输入 /0（叠碎片是独立功能，见 stack_shards）。
    开包前一定是「结算弹窗已经自己散掉、画面稳定在等待画面」，否则不开包。
    全程带背包守卫：只要背包被游戏收走（怪物贴上来开战、画面被切走），立刻停手，
    不再按背包坐标点任何东西，并把这一轮标记成「被打断」交给调度层下一场补丢。

    :param with_page_turn: 为 True 时，第一页丢卡结束、关闭背包之前，先做一次背包翻页
        （下一页 -> 第一页 -> 下一页），并在停留的第二页再执行一次丢卡，最后关闭背包。
    :return: (识别为垃圾卡的格数, 丢弃成功的格数)
    """
    global _bag_lost_last, _deferred_last
    _bag_lost_last = False
    _deferred_last = False
    if hwnd is None or (stop_event is not None and stop_event.is_set()):
        return 0, 0
    if stop_event is None:
        # 外部没给停止信号时用永不置位的信号，保证后续判断逻辑不需要处处判空
        stop_event = threading.Event()
    log(f"[{label}] {name} 开始一轮丢卡检查", color="green")
    core.activate_window(hwnd)
    time.sleep(1)

    # 0) 这一组刚点完结算、还没打完这一场：整轮推迟，一个坐标都不点。
    #    否则这里会把这一组按在战斗/结算画面上一两分钟（丢卡期间本组不点结算，反而更容易卡住）
    if core.detect_stage(hwnd, update_state=False) == core.STAGE_BATTLE:
        _deferred_last = True
        log(f"[{label}] {name} 还在战斗画面里（刚点结算进了下一场），这一场先不丢卡，"
            f"打完下一场再判断", color="yellow")
        return 0, 0

    # 1) 等这场战斗的结算画面自己消失（不点结算）、画面稳定回到等待画面，再开背包丢卡
    if not _wait_settle_gone(hwnd, label, name, stop_event):
        _deferred_last = True
        return 0, 0
    if not _yield_for_urgent(hwnd, label, stop_event):
        return 0, 0

    # 2) Ctrl+E 打开背包，并确认背包界面真的显示出来了（每次按键后都等它画完再判断）
    if not _ensure_bag_open(hwnd):
        log(f"[{label}] {name} 背包始终没显示出来，本轮跳过该窗口（请确认窗口未被遮挡）", color="red")
        return 0, 0

    junk_count = 0
    success_count = 0
    try:
        # 3) 先确认背包停在第一页：上一轮翻页丢卡结束时背包停在第二页，若游戏记住了页号，
        #    这一轮就会一直扫第二页、漏掉第一页的卡；点一次第一页按钮保证从第一页开始
        rect = core.get_window_rect(hwnd)
        first_page_x, first_page_y = core.to_absolute(rect, BAG_PAGE_FIRST_POINT)
        _bag_guard(hwnd, label, name, "点回第一页之前")
        log(f"[{label}] {name} 背包确认回到第一页 ({BAG_PAGE_FIRST_POINT[0]}, {BAG_PAGE_FIRST_POINT[1]})", color="white")
        _click(first_page_x, first_page_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)

        # 4) 第一页逐格识别并丢弃
        junk_count, success_count = _discard_bag_slots(hwnd, label, name, "第一页", stop_event)

        # 4b) 第一页整页都是水晶/魔石这类非卡片物品（既没卡也没空槽）时，翻到第二页去找卡
        page2_scanned = False
        if junk_count == 0 and not stop_event.is_set() and _page_full_of_other_items(hwnd):
            log(f"[{label}] {name} 第一页 20 格全被水晶/魔石等物品占满（无卡片、无空槽），翻到第二页继续检查",
                color="white")
            _bag_guard(hwnd, label, name, "翻到第二页之前")
            next_x, next_y = core.to_absolute(core.get_window_rect(hwnd), BAG_PAGE_NEXT_POINT)
            _click(next_x, next_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)
            page2_scanned = True
            page2_junk, page2_success = _discard_bag_slots(hwnd, label, name, "第二页", stop_event)
            junk_count += page2_junk
            success_count += page2_success
            if page2_junk == 0:
                if _page_full_of_other_items(hwnd):
                    log(f"[{label}] {name} 第二页 20 格也全是非卡片物品（水晶/魔石等），没有可丢的卡",
                        color="white")
                else:
                    log(f"[{label}] {name} 第二页没有可丢的卡", color="white")

        # 5) 需要额外翻页丢卡时：关闭背包前先翻到第二页再丢一次（前面已为整页无卡翻过页就不再重复）
        if with_page_turn and not page2_scanned and not stop_event.is_set():
            _flip_bag_pages(hwnd, label, name, stop_event)
            if not stop_event.is_set():
                page2_junk, page2_success = _discard_bag_slots(hwnd, label, name, "第二页", stop_event)
                junk_count += page2_junk
                success_count += page2_success
    except BagLost:
        # 背包被收走：本轮到此为止，一个坐标都不再点（此时按 Ctrl+E 反而会把背包重新打开）
        _bag_lost_last = True
        log(f"[{label}] {name} 本轮丢卡被打断（背包被收走），已丢弃 {success_count} 格；"
            f"等这场战斗打完再补丢一次", color="yellow")
        return junk_count, success_count

    # 6) 全部卡片处理完毕，Ctrl+E 关闭背包；关完再确认一次，避免背包留在打开状态挡住宿挂点击
    _yield_for_urgent(hwnd, label, stop_event)
    _close_bag_if_open(hwnd, label, name)

    log(f"[{label}] {name} 本轮丢卡结束：识别垃圾 {junk_count} 格，成功丢弃 {success_count} 格", color="green")
    return junk_count, success_count


# ============ 一轮丢卡 ============

def discard_round(targets, stop_event, lock_label: str = "丢卡", holds=None) -> dict:
    """一轮丢卡：独占场景操作权 -> 串行处理各窗口（每个窗口都翻页丢两页）-> 释放操作权。

    每个窗口固定做「第一页丢一次 + 翻到第二页再丢一次」（用户要求：不再看魔力决定，
    只要丢卡就强制翻页）。第一页整页被水晶/魔石塞满时本来就会提前翻页，这种窗口只扫两页一次。

    多点挂机时「丢卡不影响别的窗口」靠两件事：
        1) holds 里只把「正在丢的这一组」标成暂停（那一组不再点鼠标、让画面自然回到等待），
           其它组照常打怪；
        2) 每丢一格 / 每次翻页 / 开关背包之前都看一眼有没有别的组急着点结算进战斗，
           有就先让出鼠标让它点完（_yield_for_urgent），回来再接着丢。

    :param targets: [(组标识, 角色名, 窗口句柄), ...]；窗口缺失的条目自动跳过
    :param holds: {组标识: threading.Event}，进到某组时 set、离开时 clear；None 表示不做（单组/测试）
    :return: {"windows": 实际处理的窗口数, "junk": 识别垃圾格数, "success": 丢弃成功格数,
        "page_turn": 本轮是否翻页（现在恒为 True）, "bag_lost": 是否有窗口丢卡途中被战斗打断（背包被收走）,
        "lost_windows": 被打断的窗口描述列表, "deferred": 是否有窗口因为还在战斗/结算没散而整轮推迟}
    """
    summary = {"windows": 0, "junk": 0, "success": 0, "page_turn": True,
               "bag_lost": False, "lost_windows": [], "deferred": False}
    if stop_event.is_set():
        return summary
    targets = [(label, name, hwnd) for label, name, hwnd in targets if hwnd is not None]
    if not targets:
        log("没有可用窗口，跳过本轮丢卡", color="yellow")
        return summary

    holds = holds or {}
    held = None                     # 当前被暂停挂机的那一组

    def _hold(label):
        """切到某一组：先把上一组放开，再暂停这一组（只停要丢卡的那一组）。"""
        nonlocal held
        if held is not None and held is not label:
            previous = holds.get(held)
            if previous is not None:
                previous.clear()
            held = None
        if label in holds and held != label:
            holds[label].set()
            held = label

    # 丢卡全程独占场景操作权：各组挂机在此刻被挡在取锁处，不会跟丢卡抢鼠标
    if not core.acquire_scene_lock(stop_event, lock_label, "开包丢卡"):
        for event in holds.values():
            event.clear()
        return summary
    try:
        log("丢卡开始" + ("，正在丢卡的那一组先停手，其它组照常打" if holds else "，挂机已暂停"),
            color="yellow")
        with_page_turn = True
        log("本轮每个窗口都翻页丢卡：第一页丢完翻到第二页再丢一遍", color="yellow")
        for label, name, hwnd in targets:
            if stop_event.is_set():
                break
            _hold(label)
            junk, success = discard_window(hwnd, label, name, with_page_turn, stop_event)
            summary["windows"] += 1
            summary["junk"] += junk
            summary["success"] += success
            if _bag_lost_last:
                summary["bag_lost"] = True
                summary["lost_windows"].append(f"{label}-{name}")
            elif _deferred_last:
                summary["deferred"] = True
    finally:
        for event in holds.values():
            event.clear()
        core.release_scene_lock()
        log("丢卡结束，恢复挂机", color="green")
    return summary


# ============ 自动吃料理 / 喝血瓶 ============

def _item_template_paths(kind) -> list:
    """某一类物品的模板文件列表（images/items/food_*.png / images/items/potion_*.png）。"""
    pattern = ITEM_FOOD_GLOB if kind == "food" else ITEM_POTION_GLOB
    return sorted(glob.glob(os.path.join(ITEMS_DIR, pattern)))


def _item_templates(kind) -> list:
    """读取（并缓存）某一类物品的灰度模板；缺文件时返回空列表，由调用方提示。"""
    paths = _item_template_paths(kind)
    templates = []
    for path in paths:
        if path in _item_template_cache:
            template = _item_template_cache[path]
        else:
            template = core._load_gray_template(path)
            _item_template_cache[path] = template
        if template is not None:
            templates.append((path, template))
    return templates


def _cursor_over_bag(hwnd) -> bool:
    """鼠标此刻是不是正压在背包面板上（压着格子就会盖出提示框，读图会误判）。"""
    try:
        pos = pyautogui.position()
        rect = core.get_window_rect(hwnd)
    except Exception:
        return False
    if not rect or pos is None:
        return False
    left, top = core.to_absolute(rect, (BAG_PANEL_REGION["left"], BAG_PANEL_REGION["top"]))
    right, bottom = core.to_absolute(rect, (BAG_PANEL_REGION["right"], BAG_PANEL_REGION["bottom"]))
    x, y = getattr(pos, "x", None), getattr(pos, "y", None)
    if x is None or y is None:
        return False
    return left <= x <= right and top <= y <= bottom


def _find_item_slot(hwnd, kind):
    """在背包 20 格里找出这一类物品所在的格子。

    :return: (格名, 格子区域, 匹配分)；没识别到返回 None
    """
    templates = _item_templates(kind)
    if not templates:
        kind_text = "料理" if kind == "food" else "血瓶"
        log(f"背包里没有{kind_text}的图标模板（images/items/"
            f"{'food_*.png' if kind == 'food' else 'potion_*.png'}），"
            f"没法自动使用：请把{kind_text}图标截图放进 images\\items 目录后再试", color="red")
        return None
    # 鼠标还压在背包上（例如上一口点完「人」就停在那儿）就先挪开：光标挡住的那格图标会认不出来
    if _cursor_over_bag(hwnd):
        _park_mouse(hwnd)
    best = None
    for slot_name in BAG_SLOT_NAMES:
        region = getattr(rectangles, slot_name)
        try:
            gray = core.grab_region_gray(hwnd, region)
        except Exception:          # 截图失败：这一格跳过
            continue
        padded = _cv2.copyMakeBorder(gray, SLOT_MATCH_PAD, SLOT_MATCH_PAD,
                                     SLOT_MATCH_PAD, SLOT_MATCH_PAD, _cv2.BORDER_REPLICATE)
        for path, template in templates:
            if template.shape[0] > padded.shape[0] or template.shape[1] > padded.shape[1]:
                continue
            score = float(_cv2.matchTemplate(padded, template, _cv2.TM_CCOEFF_NORMED).max())
            if score >= ITEM_MATCH_THRESHOLD and (best is None or score > best[2]):
                best = (slot_name, region, score, path)
    return best


def member_dialog_order(party_names, holder_name) -> list:
    """成员列表的显示顺序：持有物品的人自己排第一，其余按队伍原顺序往下排。

    例：队伍 花園たえ、戸山香澄、牛込りみ、山吹沙綾、市ヶ谷有咲，料理在戸山香澄包里，
    列表就是 戸山香澄、花園たえ、牛込りみ、山吹沙綾、市ヶ谷有咲（最多 5 行）。
    """
    order = [holder_name] + [name for name in party_names if name != holder_name]
    return order[:len(ITEM_MEMBER_POINTS)]


def _click_window_point(hwnd, rel_point, who="", double=False) -> bool:
    """在指定窗口里点一个窗口相对坐标（真实鼠标）。

    点之前先确认窗口就在前台：自动料理/血瓶要连点好几个坐标（格子、成员行、「人」），
    中途被丢卡或别的组切走前台的话，这一下就会点到别人的窗口上，所以每一下都先看一眼，
    不在前台就切回来，切不回来这次干脆不点（下一轮再补，不能瞎点）。
    """
    if not core.window_is_foreground(hwnd):
        core.activate_window(hwnd)
        time.sleep(0.3)
        if not core.window_is_foreground(hwnd):
            log(f"{who}窗口不在前台，这次不点（免得点到别的窗口上）", color="yellow")
            return False
    rect = core.get_window_rect(hwnd)
    abs_x, abs_y = core.to_absolute(rect, rel_point)
    pyautogui.moveTo(abs_x, abs_y)
    time.sleep(SLOT_CLICK_DELAY)
    if double:
        pyautogui.doubleClick(abs_x, abs_y)
    else:
        pyautogui.click(abs_x, abs_y)
    return True


def wait_bag_ready(hwnd, label="", name="", stop_event=None, timeout=None) -> bool:
    """等画面真正停稳在等待画面（战斗/结算都过去了），再允许开背包。

    结算弹窗是半透明压着整个画面的：它没散就按 Ctrl+E，背包虽然开了却被弹窗盖住，
    `_bag_looks_open` 认成「没开」→ 再按一次 Ctrl+E 又把刚打开的包关掉，
    于是出现「反复打开又关闭背包」而且一次也吃不上（用户实测就是这个现象）。
    刚切回等待画面的头一两秒弹窗还在淡出，所以要求连续几次都是等待画面才算稳。

    :return: True 表示画面已稳定、可以开包；False 表示还在战斗/超时/收到停止信号
    """
    who = f"[{label}] {name} " if name else ""
    limit = ITEM_READY_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + limit
    told_battle = False
    told_settle = False

    def _pause(seconds) -> bool:
        if stop_event is None:
            time.sleep(seconds)
            return True
        return core.wait_seconds(seconds, stop_event)

    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        stage = core.detect_stage(hwnd, update_state=False)
        if stage == core.STAGE_BATTLE:
            if not told_battle:
                told_battle = True
                log(f"{who}还在战斗画面，开不了背包，等这场打完再补", color="white")
            if not _pause(ITEM_READY_GAP):
                return False
            continue
        if stage != core.STAGE_WAITING:
            if not told_settle:
                told_settle = True
                log(f"{who}结算画面还没消失，等它自己散干净再开背包", color="white")
            if not _pause(ITEM_READY_GAP):
                return False
            continue
        stable = True
        for _ in range(ITEM_READY_CHECKS):
            if not _pause(ITEM_READY_GAP):
                return False
            if core.detect_stage(hwnd, update_state=False) != core.STAGE_WAITING:
                stable = False
                told_settle = False      # 又回到结算/战斗了：下一次重新提示
                break
        if stable:
            return True
    log(f"{who}等了 {int(limit)} 秒画面还没稳定在等待画面，这次先不开背包", color="yellow")
    return False


def _ensure_bag_open_for_items(hwnd, kind, kind_text, label, holder_name) -> bool:
    """自动料理/血瓶专用的开包判定：页签/底色都认不出时，用「格子里能匹配到目标物品」兜底。

    背包被同一种料理塞满时格子底色几乎被盖光（页签模板万一也糊了），
    但只要能在这 20 格里匹配到 0.80 以上的料理图标，背包就一定在眼前
    （大地图/等待画面上不会出现 46x46 的物品图标匹配）。
    """
    if _ensure_bag_open(hwnd, simple=True):
        return True
    if _find_item_slot(hwnd, kind) is None:
        return False
    log(f"[{label}] {holder_name} 背包页签没认出来，但格子里能匹配到{kind_text}，按「已打开」处理",
        color="white")
    _unverified_open_press.pop(hwnd, None)
    return True


def use_items_from_bag(hwnd, label, holder_name, kind, targets, party_names,
                       still_needs=None, max_rounds=None, report=None) -> list:
    """打开持有者的背包，把料理/血瓶一格一格用到指定角色身上。

    一次完整操作（用户口径）：双击背包里匹配到的第一个料理/血瓶格子 → 弹出的成员列表里
    点「谁缺就点谁」那一行（本人第一行、队友依次往下）→ 再点「人」→ 物品生效。

    :param hwnd: 持有物品那个角色的窗口
    :param party_names: 队伍 5 人的名字（顺序即队伍顺序，用来算成员列表的行号）
    :param targets: 要给谁用（[角色名, ...]，必须是本队成员）
    :param still_needs: 可选的复查回调 (角色名) -> 是否还需要再来一口；给 None 就每人只用一次
    :param max_rounds: 同一个人最多连着用几口（默认 ITEM_USE_MAX_ROUNDS）
    :param report: 可选的结果回执字典，填 bag_open/item_found 两个键：
                   bag_open=False 表示背包这次没开起来（画面没停稳/按键没生效，稍后重试即可）；
                   item_found=False 表示包开了但 20 格里没匹配到料理/血瓶（该补货了）
    :return: 真正下过单的角色名列表（补没补上由调用方再读血魔确认）
    """
    if hwnd is None or not targets:
        if report is not None:
            report["bag_open"] = False
            report["item_found"] = False
        return []
    kind_text = "料理" if kind == "food" else "血瓶"
    order = member_dialog_order(party_names, holder_name)
    rounds_limit = max_rounds or ITEM_USE_MAX_ROUNDS
    used = []
    if report is not None:
        report.setdefault("bag_open", False)
        report.setdefault("item_found", False)

    core.activate_window(hwnd)
    time.sleep(0.4)
    # 只按一次 Ctrl+E：画面已经等稳了，一次没开成就是真的没开成，
    # 绝不再「关一次再开一次」——那正是把刚打开的背包又关掉、反复开关的根源
    if not _ensure_bag_open_for_items(hwnd, kind, kind_text, label, holder_name):
        log(f"[{label}] {holder_name} 背包没打开（画面可能还没停稳），稍后重试", color="yellow")
        return []
    if report is not None:
        report["bag_open"] = True
    try:
        for name in targets:
            if name not in order:
                log(f"[{label}] {name} 不在 {holder_name} 的队伍列表里，这口{kind_text}跳过",
                    color="yellow")
                continue
            row_point = ITEM_MEMBER_POINTS[order.index(name)]
            for attempt in range(1, rounds_limit + 1):
                # 每用一次背包都可能被游戏关掉（用完后自动收包）：每一口之前都先确认包还开着
                if (used or attempt > 1) and not _ensure_bag_open_for_items(
                        hwnd, kind, kind_text, label, holder_name):
                    log(f"[{label}] {holder_name} 背包没打开，这一口{kind_text}先不做", color="yellow")
                    break
                found = _find_item_slot(hwnd, kind)
                if found is None:
                    log(f"[{label}] {holder_name} 背包里没认出{kind_text}，这口不吃了", color="yellow")
                    break
                if report is not None:
                    report["item_found"] = True
                slot_name, region, score, _path = found
                log(f"[{label}] 双击{kind_text}给 {name}（{slot_name}，匹配分 {score:.2f}，"
                    f"第 {attempt} 口）", color="white")
                if not _click_window_point(hwnd, _slot_center(region), f"[{label}] {holder_name} ",
                                           double=True):
                    break
                # 第一层：成员列表，点这个人的那一行
                time.sleep(ITEM_MEMBER_DELAY)
                if not _click_window_point(hwnd, row_point, f"[{label}] {holder_name} "):
                    break
                # 第二层：人 / 宠物，点「人」
                time.sleep(ITEM_ANSWER_DELAY)
                if not _click_window_point(hwnd, ITEM_PICK_PERSON_POINT,
                                           f"[{label}] {holder_name} "):
                    break
                time.sleep(ITEM_DONE_DELAY)
                used.append(name)
                # 血瓶这类「补一点」的东西：复查还没到安全线就再来一口
                if still_needs is None or not still_needs(name):
                    break
                if attempt >= rounds_limit:
                    log(f"[{label}] {name} 用了 {attempt} 口{kind_text}还没到安全线，先停手（下一轮再看）",
                        color="yellow")
                    break
                log(f"[{label}] {name} 还没到安全线，再补一口{kind_text}", color="white")
    finally:
        _close_bag_if_open(hwnd, label, holder_name)
    if used:
        names = list(dict.fromkeys(used))
        log(f"[{label}] 这一轮给 {'、'.join(names)} 用了{kind_text}", color="green")
    return used


def use_item_from_bag(hwnd, label, holder_name, kind, target_name=None, party_names=(),
                      still_needs=None, max_rounds=None) -> bool:
    """给单个角色用一次料理/血瓶（use_items_from_bag 的单人版，方便直接调用）。

    :return: True 表示确实下过单（血魔是否补上来由调用方再读一次确认）
    """
    names = list(party_names) or [holder_name]
    if target_name is None:
        target_name = holder_name
    used = use_items_from_bag(hwnd, label, holder_name, kind, [target_name], names,
                              still_needs=still_needs, max_rounds=max_rounds)
    return target_name in used
