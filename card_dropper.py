"""定时开包丢卡：识别并丢弃普通卡与银卡，支持翻页丢卡与魔力兜底判定。

从 money_kannabela.py 抽出的丢卡能力，供 auto_fight_anywhere.py（任意编队）调用。
底层窗口/画面能力统一走 fight_core，鼠标操作在丢卡整轮里独占场景锁，
所以丢卡期间各队挂机不会抢鼠标。
"""
import os
import threading
import time
from typing import Any

import cv2
import numpy as np
import pyautogui

import fight_core as core
import rectangles
from fight_core import log

# cv2 为二进制扩展，类型存根不完整，静态分析易误报；别名标注为 Any 后按实际运行处理
_cv2: Any = cv2

# ============ 定时节奏 ============
# 每隔多少秒执行一轮开包丢卡（5 分钟）
DROP_INTERVAL = 300
# 第一轮丢卡的首次延迟：脚本启动后 10 分钟才执行第一次，之后按 DROP_INTERVAL 周期执行
DROP_FIRST_INTERVAL = 600

# ============ 卡片识别 ============
# 垃圾卡 / 空槽模板路径
SILVER_CARD_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "item_silver_card.png")
NORMAL_CARD_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "item_normal_card.png")
NOTHING_TPL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images", "item_nothing.png")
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
# 单击垃圾格子后的停留秒数；拖到落点后再次点击前的停留秒数
SLOT_CLICK_DELAY = 0.5
DROP_POINT_DELAY = 0.5
# 输入 /0 后等待回到等待画面的超时（秒）
DISCARD_WAIT_TIMEOUT = 120.0
# 额外丢卡阈值：全部角色魔力（当前魔法值）均小于该值时，本轮改为翻页丢卡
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

# 各角色最近一次成功读取的魔力值（角色名 -> 当前魔法值），用于本次读取失败时兜底判断
_last_mp_values: dict = {}


def reset_mp_cache() -> None:
    """清空魔力兜底缓存（每轮脚本启动时调用，避免沿用上次运行的旧数据）。"""
    _last_mp_values.clear()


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


def _open_bag(hwnd) -> None:
    """前置窗口并按 Ctrl+E 打开背包，等待界面刷新。"""
    core.activate_window(hwnd)
    time.sleep(0.5)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def _close_bag(hwnd) -> None:
    """前置窗口并按 Ctrl+E 关闭背包，等待界面刷新。"""
    core.activate_window(hwnd)
    time.sleep(0.5)
    pyautogui.hotkey("ctrl", "e", interval=0.3)
    time.sleep(BAG_OPEN_DELAY)


def _bag_looks_open(hwnd) -> bool:
    """确认背包界面确实已显示：看格子背景是不是背包的米黄底色（与页内内容无关）。

    整页被水晶、魔石塞满时既没有卡也没有空槽，用内容判定会把已打开的背包误判成没打开。
    """
    panel_rgb = core.grab_region_rgb(hwnd, BAG_PANEL_REGION)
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
    """当前背包页是否 20 格都被非卡片物品（水晶、魔石等）占满：没有空格、也没有可丢的卡。"""
    panel_rgb = core.grab_region_rgb(hwnd, BAG_PANEL_REGION)
    for slot_name in BAG_SLOT_NAMES:
        cream, content = _slot_color_stats(panel_rgb, getattr(rectangles, slot_name))
        if cream < BAG_SLOT_CREAM_RATIO:
            return False
        if content < SLOT_CONTENT_RATIO:
            return False
    return True


# ============ 丢卡动作 ============

def _drop_junk_card(hwnd, region, label, name, index, page_label, stop_event) -> str:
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
        for index, slot_name in enumerate(BAG_SLOT_NAMES, start=1):
            if stop_event.is_set():
                return junk_count + pass_junk, success_count + pass_success
            if slot_name in unresolved:
                continue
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


def _flip_bag_pages(hwnd, label, name) -> None:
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
        abs_x, abs_y = core.to_absolute(rect, point)
        log(f"[{label}] {name} 背包翻页：{step_desc} ({point[0]}, {point[1]})", color="white")
        _click(abs_x, abs_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)


def discard_window(hwnd, label, name, with_page_turn: bool = False, stop_event=None) -> tuple:
    """对单个窗口执行一轮开包丢卡：等回等待画面 -> /0 回车 -> 开包 -> 逐格识别丢弃。

    :param with_page_turn: 为 True 时，第一页丢卡结束、关闭背包之前，先做一次背包翻页
        （下一页 -> 第一页 -> 下一页），并在停留的第二页再执行一次丢卡，最后关闭背包。
    :return: (识别为垃圾卡的格数, 丢弃成功的格数)
    """
    if hwnd is None or (stop_event is not None and stop_event.is_set()):
        return 0, 0
    if stop_event is None:
        # 外部没给停止信号时用永不置位的信号，保证后续判断逻辑不需要处处判空
        stop_event = threading.Event()
    log(f"[{label}] {name} 开始一轮丢卡检查", color="green")
    core.activate_window(hwnd)
    time.sleep(1)

    # 1) 等待战斗结束回到等待画面
    core.wait_for_stage(hwnd, (core.STAGE_WAITING,), stop_event, DISCARD_WAIT_TIMEOUT)
    if stop_event.is_set():
        return 0, 0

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
        return 0, 0

    # 4) 先确认背包停在第一页：上一轮翻页丢卡结束时背包停在第二页，若游戏记住了页号，
    #    这一轮就会一直扫第二页、漏掉第一页的卡；点一次第一页按钮保证从第一页开始
    rect = core.get_window_rect(hwnd)
    first_page_x, first_page_y = core.to_absolute(rect, BAG_PAGE_FIRST_POINT)
    log(f"[{label}] {name} 背包确认回到第一页 ({BAG_PAGE_FIRST_POINT[0]}, {BAG_PAGE_FIRST_POINT[1]})", color="white")
    _click(first_page_x, first_page_y, move_delay=SLOT_CLICK_DELAY, click_delay=BAG_PAGE_TURN_DELAY)

    # 5) 第一页逐格识别并丢弃
    junk_count, success_count = _discard_bag_slots(hwnd, label, name, "第一页", stop_event)

    # 5b) 第一页整页都是水晶/魔石这类非卡片物品（既没卡也没空槽）时，翻到第二页去找卡
    page2_scanned = False
    if junk_count == 0 and not stop_event.is_set() and _page_full_of_other_items(hwnd):
        log(f"[{label}] {name} 第一页 20 格全被水晶/魔石等物品占满（无卡片、无空槽），翻到第二页继续检查",
            color="white")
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

    # 6) 需要额外翻页丢卡时：关闭背包前先翻到第二页再丢一次（前面已为整页无卡翻过页就不再重复）
    if with_page_turn and not page2_scanned and not stop_event.is_set():
        _flip_bag_pages(hwnd, label, name)
        if not stop_event.is_set():
            page2_junk, page2_success = _discard_bag_slots(hwnd, label, name, "第二页", stop_event)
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
    return junk_count, success_count


def _remember_mp(name, cur_mp: int) -> None:
    """记录角色最近一次成功读取的魔力值，供后续魔力读取失败时兜底。"""
    _last_mp_values[name] = cur_mp


def read_mp_with_fallback(name, hwnd, label):
    """读取角色当前魔力（多次复核）；读取失败时用上次成功读取的魔力值兜底。

    :return: (当前魔力值, 是否来自兜底)；读取失败且从未成功读取过该角色魔力时返回 (None, False)。
    """
    _hp_pair, mp_pair = core.read_hp_mp_confirmed(hwnd)
    if mp_pair is not None:
        cur_mp, max_mp = mp_pair
        _remember_mp(name, cur_mp)
        log(f"[{label}] {name} 当前魔力 {cur_mp}/{max_mp}", color="white")
        return cur_mp, False

    last_mp = _last_mp_values.get(name)
    if last_mp is None:
        log(f"[{label}] {name} 魔力读取失败且无历史魔力值可用，本次不做额外丢卡", color="yellow")
        return None, False
    log(f"[{label}] {name} 魔力读取失败，沿用上次读取的魔力 {last_mp} 兜底判断", color="yellow")
    return last_mp, True


def all_mp_low(targets, threshold: int = MP_LOW_THRESHOLD) -> bool:
    """判定本次运行的全部角色魔力是否都小于 threshold。

    :param targets: [(组标识, 角色名, 窗口句柄), ...]
    单个角色魔力读取失败时用该角色上次成功读取的魔力值兜底，避免一直判不出结果而始终不做额外丢卡；
    从未成功读取过该角色魔力、或窗口缺失时仍返回 False，不做额外丢卡。
    """
    readings = []
    for label, name, hwnd in targets:
        if hwnd is None:
            log(f"[{label}] {name} 窗口缺失，无法判定魔力，本次不做额外丢卡", color="yellow")
            return False
        cur_mp, _from_fallback = read_mp_with_fallback(name, hwnd, label)
        if cur_mp is None:
            return False
        readings.append((label, name, cur_mp))

    if not readings:
        log("没有可用角色判定魔力，本次不做额外丢卡", color="yellow")
        return False

    expected = len(targets)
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


# ============ 一轮丢卡 ============

def discard_round(targets, stop_event, lock_label: str = "丢卡") -> dict:
    """一轮丢卡：独占场景操作权 -> 判断是否翻页丢卡 -> 串行处理各窗口 -> 释放操作权。

    :param targets: [(组标识, 角色名, 窗口句柄), ...]；窗口缺失的条目自动跳过
    :return: {"windows": 实际处理的窗口数, "junk": 识别垃圾格数, "success": 丢弃成功格数, "page_turn": 是否翻页丢卡}
    """
    summary = {"windows": 0, "junk": 0, "success": 0, "page_turn": False}
    if stop_event.is_set():
        return summary
    targets = [(label, name, hwnd) for label, name, hwnd in targets if hwnd is not None]
    if not targets:
        log("没有可用窗口，跳过本轮丢卡", color="yellow")
        return summary

    # 丢卡全程独占场景操作权：各队挂机在此刻被挡在取锁处，不会跟丢卡抢鼠标
    if not core.acquire_scene_lock(stop_event, lock_label, "开包丢卡"):
        return summary
    try:
        log("丢卡开始，挂机已暂停", color="yellow")
        with_page_turn = all_mp_low(targets)
        summary["page_turn"] = with_page_turn
        if with_page_turn:
            log(f"全部角色魔力均小于 {MP_LOW_THRESHOLD}，本轮执行翻页丢卡，不再重复常规丢卡", color="yellow")
        for label, name, hwnd in targets:
            if stop_event.is_set():
                break
            junk, success = discard_window(hwnd, label, name, with_page_turn, stop_event)
            summary["windows"] += 1
            summary["junk"] += junk
            summary["success"] += success
    finally:
        core.release_scene_lock()
        log("丢卡结束，恢复挂机", color="green")
    return summary
