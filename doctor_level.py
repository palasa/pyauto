from typing import Any

import cv2

import rectangles
from digit_match import grab_region_gray
from window_utils import grab_region_rgb
import heal_config as config

# cv2 为二进制扩展，类型存根不完整，静态分析易误报；别名标注为 Any 后按实际运行处理
_cv2: Any = cv2

_skill_level_tpl = None


def _get_skill_level_template(size):
    """惰性加载标题栏灰度模板，并缩放到截图区域尺寸；模板缺失时返回 None。"""
    global _skill_level_tpl
    if _skill_level_tpl is None:
        gray = _cv2.imread(config.SKILL_LEVEL_TPL_PATH, _cv2.IMREAD_GRAYSCALE)
        if gray is None:
            return None
        _skill_level_tpl = gray
    if _skill_level_tpl.shape[1] == size[0] and _skill_level_tpl.shape[0] == size[1]:
        return _skill_level_tpl
    return _cv2.resize(_skill_level_tpl, size, interpolation=_cv2.INTER_AREA)


def _best_match_score(gray, template) -> float:
    """区域四周补边后滑动模板取最佳匹配分，容忍窗口边框导致的 1~2px 错位。"""
    pad = config.SKILL_MATCH_PAD
    padded = _cv2.copyMakeBorder(gray, pad, pad, pad, pad, _cv2.BORDER_REPLICATE)
    result = _cv2.matchTemplate(padded, template, _cv2.TM_CCOEFF_NORMED)
    return float(result.max())


def is_skill_window_open(doctor_hwnd) -> bool:
    """截取 HEAL_SKILL_LEVEL 标题栏区域并与模板滑动比对，最佳相似度达标即视为列表已打开。"""
    region = rectangles.HEAL_SKILL_LEVEL
    gray = grab_region_gray(doctor_hwnd, region)
    size = (region["right"] - region["left"], region["bottom"] - region["top"])
    template = _get_skill_level_template(size)
    if template is None:
        return False
    score = _best_match_score(gray, template)
    return score >= config.SKILL_LEVEL_MATCH_THRESHOLD


def _read_level_colors(doctor_hwnd):
    """一次截取包含全部等级标记点的一小块区域，返回每个标记点的 (r, g, b)。

    标记点都在同一竖列上，整块截一次比逐点各截一次快得多。
    """
    positions = config.HEAL_LEVEL_POSITIONS
    left = min(p[0] for p in positions)
    right = max(p[0] for p in positions) + 1
    top = min(p[1] for p in positions)
    bottom = max(p[1] for p in positions) + 1
    arr = grab_region_rgb(doctor_hwnd, {"left": left, "top": top, "right": right, "bottom": bottom})
    return [(int(arr[y - top, x - left][0]),
             int(arr[y - top, x - left][1]),
             int(arr[y - top, x - left][2])) for x, y in positions]


def _is_level_exists(color) -> bool:
    """该等级是否存在：等级行的背景色应是 (84,82,67)，三通道偏差都在容差内即存在。

    游戏里没有的等级不会画出这一行，那个位置透出的是地图/画面的颜色（各张地图都不一样，
    甚至可能是纯黑），所以只有对上等级行本身的背景色才算“这一级有”。
    """
    if color is None:
        return False
    ref = config.LEVEL_EXISTS_COLOR
    tol = config.LEVEL_COLOR_TOLERANCE
    return all(abs(c - r) <= tol for c, r in zip(color, ref))


def detect_doctor_level(doctor_hwnd) -> int | None:
    """判断治疗等级列表是否已打开，并返回医生拥有的最大治疗等级(1~10)。

    先按 HEAL_SKILL_LEVEL 标题栏区域截图与模板比对：未匹配上则视为窗口未打开，返回 None；
    已打开后逐个等级位置取背景色，背景色是等级行底色 (84,82,67) 的才算该等级存在，
    取存在的最高一级作为医生最大治疗等级；一级都对不上则同样返回 None。
    """
    if not is_skill_window_open(doctor_hwnd):
        return None

    colors = _read_level_colors(doctor_hwnd)
    levels = [idx for idx, color in enumerate(colors, start=1) if _is_level_exists(color)]
    return max(levels) if levels else None
