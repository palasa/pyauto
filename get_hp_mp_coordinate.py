import time

import numpy as np

import rectangles
from digit_match import grab_region_gray, recognize_gray, recognize_location_ex
from window_utils import activate_window, find_first_window

DOCTOR_WINDOW_TITLE = "安侑真"

# ============ 血蓝 HUD 的两套坐标（按画面状态切换）============
# 实测（646x509 窗口）：战斗画面里整块 HUD 靠上，等待/结算画面里整块下移 17 像素。
#   battle     ：生命数字顶 y=28，魔力数字顶 y=38
#   waiting    ：生命数字顶 y=45，魔力数字顶 y=55
#   settlement ：同等待画面
# 数字横向范围：当前值在左（约 x=30 起），最大值在右（约 x=65 起），4 位数也不会超出。
HUD_ROW_TOP_BY_STAGE = {
    "battle": (28, 38),
    "waiting": (45, 55),
    "settlement": (45, 55),
}
HUD_DIGIT_LEFT = 20          # 数字区左边（“生命/魔力”汉字比数字宽，会被宽度过滤掉）
HUD_DIGIT_RIGHT = 100        # 数字区右边（容纳 4 位数）
HUD_DIGIT_HEIGHT = 9         # 数字实际高度
HUD_ROW_PAD = 2              # 行高上下各留的余量

# 数字块尺寸过滤（与 digit_match 里的识别阈值一致；“/”面积太小会被滤掉）
HUD_BLOCK_MIN_H, HUD_BLOCK_MAX_H = 7, 11
HUD_BLOCK_MIN_W, HUD_BLOCK_MAX_W = 3, 6
HUD_BLOCK_MIN_AREA = 12
HUD_GROUP_GAP = 4            # 同一数字内部相邻数字块的横向间隙上限

# 当前生命值、最大生命值、当前魔法值、最大魔法值
current_hp: int = 0
max_hp: int = 0
current_mp: int = 0
max_mp: int = 0

# 地图坐标：东向坐标(EAST)、南向坐标(SOUTH)
east_coord: int = 0
south_coord: int = 0


def _read_region(hwnd, region) -> int:
    """截取指定窗口相对区域，用血蓝模板匹配识别为整数。"""
    gray = grab_region_gray(hwnd, region)
    return recognize_gray(gray)


# 坐标读取失败重试次数与每次间隔秒数（刚切回等待画面时 HUD 数字可能尚未刷新）
LOCATION_READ_RETRIES = 3
LOCATION_RETRY_DELAY = 0.3


def _read_location_region(hwnd, region) -> tuple[int, bool]:
    """截取指定窗口相对区域，用坐标模板匹配识别。

    :return: (识别整数, 是否识别到有效数字块)
    """
    gray = grab_region_gray(hwnd, region)
    return recognize_location_ex(gray)


def _row_region(row_top) -> dict:
    """把“某一行的数字顶边”换算成截图区域。"""
    return {
        "left": HUD_DIGIT_LEFT,
        "top": row_top - HUD_ROW_PAD,
        "right": HUD_DIGIT_RIGHT,
        "bottom": row_top + HUD_DIGIT_HEIGHT + HUD_ROW_PAD,
    }


def _split_number_groups(gray) -> list[tuple[int, int, int, int]]:
    """把一行 HUD 里的数字块按横向间隙分组，每个组是一个数（当前值 / 最大值）。

    :return: [(left, top, width, height), ...]，按左边界从左到右排序
    """
    import cv2

    bw = (gray < 128).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bw, 8)
    boxes = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if (HUD_BLOCK_MIN_H <= h <= HUD_BLOCK_MAX_H
                and HUD_BLOCK_MIN_W <= w <= HUD_BLOCK_MAX_W
                and area >= HUD_BLOCK_MIN_AREA):
            boxes.append((int(x), int(y), int(w), int(h)))
    boxes.sort(key=lambda b: b[0])

    groups: list[tuple[int, int, int, int]] = []
    for bx, by, bw_, bh in boxes:
        if groups:
            gl, gt, gw, gh = groups[-1]
            if bx - (gl + gw) <= HUD_GROUP_GAP:
                top = min(gt, by)
                bottom = max(gt + gh, by + bh)
                groups[-1] = (gl, top, max(gl + gw, bx + bw_) - gl, bottom - top)
                continue
        groups.append((bx, by, bw_, bh))
    return groups


def _read_row(hwnd, row_top) -> tuple[int, int]:
    """读一行血蓝：左边是当前值、右边是最大值；识别不到时返回 (0, 0)。"""
    gray = grab_region_gray(hwnd, _row_region(row_top))
    groups = _split_number_groups(gray)
    if len(groups) < 2:
        return 0, 0
    cur_box, max_box = groups[0], groups[-1]
    cur = recognize_gray(gray[cur_box[1]:cur_box[1] + cur_box[3],
                             cur_box[0]:cur_box[0] + cur_box[2]])
    mx = recognize_gray(gray[max_box[1]:max_box[1] + max_box[3],
                            max_box[0]:max_box[0] + max_box[2]])
    return cur, mx


def _read_by_rows(hwnd, rows) -> tuple[int, int, int, int]:
    """按给定的一对行坐标（生命行顶、魔力行顶）读取四项血蓝。"""
    cur_hp, mx_hp = _read_row(hwnd, rows[0])
    cur_mp, mx_mp = _read_row(hwnd, rows[1])
    return cur_hp, mx_hp, cur_mp, mx_mp


def _plausible(vals) -> bool:
    """四项是否都读到且数值合理（当前值不超过最大值）。"""
    cur_hp, mx_hp, cur_mp, mx_mp = vals
    return (cur_hp > 0 and mx_hp > 0 and cur_hp <= mx_hp
            and cur_mp > 0 and mx_mp > 0 and cur_mp <= mx_mp)


def read_hp_mp_by_stage(hwnd, stage) -> tuple[int, int, int, int]:
    """按当前画面状态选坐标读血蓝。

    :param stage: 画面阶段（battle / waiting / settlement），与 auto_walk_fight 的 STAGE_* 一致
    :return: (当前生命值, 最大生命值, 当前魔法值, 最大魔法值)；读不到的位置为 0
    """
    rows = HUD_ROW_TOP_BY_STAGE.get(stage)
    if rows is None:                       # 未知状态：两套坐标都试，挑能读出数的
        return read_hp_mp(hwnd)
    return _read_by_rows(hwnd, rows)


def read_hp_mp(hwnd, stage=None) -> tuple[int, int, int, int]:
    """读取单个窗口的血蓝量。

    :param stage: 画面阶段；给定则直接用对应坐标，不给则战斗/等待两套坐标都试一遍，
        取第一套能读全且合理的（这样旧的调用方不用改也能在战斗画面读到数）
    :return: (当前生命值, 最大生命值, 当前魔法值, 最大魔法值)
    """
    if stage in HUD_ROW_TOP_BY_STAGE:
        return _read_by_rows(hwnd, HUD_ROW_TOP_BY_STAGE[stage])

    best = (0, 0, 0, 0)
    best_score = -1
    seen = set()
    for rows in HUD_ROW_TOP_BY_STAGE.values():
        if rows in seen:
            continue
        seen.add(rows)
        vals = _read_by_rows(hwnd, rows)
        if _plausible(vals):
            return vals
        score = sum(1 for v in vals if v > 0)
        if score > best_score:
            best, best_score = vals, score
    return best


def refresh_hp_mp(hwnd, stage=None) -> tuple[int, int, int, int]:
    """识别医生窗口的血蓝量，回填四个全局变量。

    :param hwnd: 医生窗口句柄
    :param stage: 画面阶段（battle / waiting / settlement），不给则两套坐标都试
    :return: (当前生命值, 最大生命值, 当前魔法值, 最大魔法值)
    """
    global current_hp, max_hp, current_mp, max_mp
    current_hp, max_hp, current_mp, max_mp = read_hp_mp(hwnd, stage)
    return current_hp, max_hp, current_mp, max_mp


def read_location(hwnd):
    """单次读取地图坐标，不做重试（界面实时显示用，避免卡界面）。

    :param hwnd: 窗口句柄
    :return: (东向坐标, 南向坐标)；任一区域没识别到有效数字块时返回 None
    """
    east_val, east_ok = _read_location_region(hwnd, rectangles.EAST)
    south_val, south_ok = _read_location_region(hwnd, rectangles.SOUTH)
    if east_ok and south_ok:
        return east_val, south_val
    return None


def get_location(hwnd) -> tuple[int, int] | None:
    """读取医生窗口地图坐标（东向 EAST、南向 SOUTH），回填全局坐标变量。

    :param hwnd: 窗口句柄
    :return: (东向坐标, 南向坐标)；任一区域未识别到有效数字块时短暂重读，
        重试仍失败返回 None（全局回填 0,0），调用方应跳过本轮、下一轮再读。
    """
    global east_coord, south_coord
    for _ in range(LOCATION_READ_RETRIES):
        loc = read_location(hwnd)
        if loc is not None:
            east_coord, south_coord = loc
            return loc
        time.sleep(LOCATION_RETRY_DELAY)
    east_coord, south_coord = 0, 0
    return None


def main():
    """查找医生窗口，读取血蓝量与地图坐标并打印。"""
    hwnd = find_first_window(DOCTOR_WINDOW_TITLE)
    if hwnd is None:
        print(f"未找到窗口：{DOCTOR_WINDOW_TITLE}")
        return None

    activate_window(hwnd)
    current_hp, max_hp, current_mp, max_mp = refresh_hp_mp(hwnd)
    print(f"生命：{current_hp}/{max_hp}  魔法：{current_mp}/{max_mp}")

    loc = get_location(hwnd)
    if loc is None:
        print("坐标读取失败：未识别到有效数字")
    else:
        east_coord, south_coord = loc
        print(f"坐标：东 {east_coord}  南 {south_coord}")
    return current_hp, max_hp, current_mp, max_mp


if __name__ == "__main__":
    main()
