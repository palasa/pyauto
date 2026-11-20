"""血蓝读取自检：逐角色打印"窗口句柄 / 可见性 / 是否被遮挡 / 两套坐标的原始读数"。

用法（游戏开着的时候跑）：
    python diag_hpmp.py                 # 列出所有"唯有魔力"窗口，并按界面里的 6 个名字自检
    python diag_hpmp.py 青葉モカ 申留真  # 只查这几个角色

输出怎么看：
    - 找到 0 个窗口         -> 该角色的窗口标题里没有这个名字（或窗口已关）
    - 找到 2 个以上窗口     -> 句柄选到了别的窗口（脚本只取 z 序最上面那个）
    - 被遮挡/最小化/出屏    -> 血蓝永远读不到（HUD 是屏幕截图，看不见就是 0）
    - 只有一套坐标能读      -> 用错了画面状态（战斗/等待两套 HUD 坐标不同）
    - 两套都读 0/0          -> HUD 没显示（在结算过渡黑屏、或窗口尺寸不是 646x509）
"""

import sys

sys.path.insert(0, r"C:\pytest")

import win32gui

import fight_core as core
import get_hp_mp_coordinate as hpmp
from window_utils import find_game_window, find_windows_by_title

DEFAULT_NAMES = ["申留真", "李彩领", "青梅モモ", "Lia", "申侑娜", "上原ひまり"]

GAME_KEYWORD = "唯有魔力"
# HUD 采样点（窗口相对坐标）：生命数字区、魔力数字区各取两点，用于判断是否被别的窗口盖住
HUD_SAMPLE_POINTS = [(30, 48), (70, 48), (30, 58), (70, 58)]


def _root(hwnd):
    """取顶层窗口句柄（WindowFromPoint 可能返回子窗口）。"""
    return win32gui.GetAncestor(hwnd, 2) or hwnd


def _describe_visibility(hwnd):
    """返回 (是否可见, 说明)：最小化、出屏、被遮挡都会导致截图为空/错位。"""
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    if win32gui.IsIconic(hwnd):
        return False, "窗口已最小化（截图会失败）"

    import mss
    with mss.mss() as sct:
        mon = sct.monitors[1]
    if right <= mon["left"] or bottom <= mon["top"] or left >= mon["left"] + mon["width"] \
            or top >= mon["top"] + mon["height"]:
        return False, f"窗口完全在屏幕外 {left, top, right, bottom}"

    covered = []
    for rel_x, rel_y in HUD_SAMPLE_POINTS:
        x, y = left + rel_x, top + rel_y
        under = win32gui.WindowFromPoint((x, y))
        if under == 0:
            covered.append((rel_x, rel_y, "取不到窗口"))
            continue
        if _root(under) != _root(hwnd):
            title = win32gui.GetWindowText(_root(under))
            covered.append((rel_x, rel_y, f"被「{title}」盖住"))
    if covered:
        return False, "HUD 区域" + covered[0][2] + f"（{len(covered)}/4 个点）"

    rect = (left, top, right, bottom)
    width, height = right - left, bottom - top
    note = f"可见 {rect} {width}x{height}"
    if not (600 <= width <= 900 and 450 <= height <= 700):
        note += "（尺寸与常用 646x509 不同，HUD 行坐标可能对不上）"
    return True, note


def _read_sets(hwnd):
    """两套 HUD 坐标各读一次，返回 [(阶段, 读数), ...]。"""
    rows = []
    for stage, tops in hpmp.HUD_ROW_TOP_BY_STAGE.items():
        try:
            rows.append((stage, hpmp._read_by_rows(hwnd, tops)))
        except Exception as exc:
            rows.append((stage, f"读取异常：{exc}"))
    return rows


def check_name(name):
    """自检一个角色，返回问题摘要（空字符串表示正常）。"""
    windows = find_windows_by_title(name)
    print(f"\n===== {name} =====")
    if not windows:
        print("  找不到标题包含该名字的窗口（名字与窗口标题不一致，或窗口已关闭）")
        return "找不到窗口"

    hwnd = find_game_window(name)
    if hwnd is None:
        print("  标题含该名字的窗口里没有游戏客户端窗口（都是浏览器/登录器等同名窗口）")
        for other, title in windows:
            print(f"    非游戏窗口 hwnd={other} 标题={title!r}")
        return "同名窗口不是游戏客户端"

    if len(windows) > 1:
        print(f"  标题含该名字的窗口有 {len(windows)} 个，已按“类名+标题+尺寸”选中游戏窗口：")
        for other, title in windows:
            mark = "游戏窗口" if other == hwnd else "忽略（非游戏客户端）"
            print(f"    {mark} hwnd={other} 标题={title!r}")
    print(f"  使用 hwnd={hwnd} 标题={win32gui.GetWindowText(hwnd)!r}")

    visible, note = _describe_visibility(hwnd)
    print(f"  可见性：{'OK' if visible else '异常'} - {note}")

    stage = core.detect_stage(hwnd)
    print(f"  当前画面阶段（按该窗口自己判定）：{stage}")

    problems = []
    readable = []
    for label, values in _read_sets(hwnd):
        print(f"  坐标[{label}] 读数：{values}")
        if isinstance(values, tuple) and values[1] > 0 and values[3] > 0:
            readable.append(label)
    if not readable:
        problems.append("两套坐标都读不到（HUD 不可见/被遮挡/窗口尺寸不符）")
    elif stage in readable:
        print(f"  实际阶段 {stage} 能读，正常")
    else:
        problems.append(f"只有 {readable} 能读，当前阶段是 {stage}（可能用错了坐标）")

    if not visible:
        problems.append(note)

    summary = "；".join(problems)
    print(f"  结论：{summary or '正常'}")
    return summary


def main():
    """入口：先列全部游戏窗口，再按名字逐个自检。"""
    print("==============血蓝读取自检=================")
    from window_utils import find_game_windows
    game_windows = find_game_windows()
    print(f"游戏客户端窗口共 {len(game_windows)} 个：")
    for hwnd, name in game_windows:
        print(f"  hwnd={hwnd} 角色={name!r} 标题={win32gui.GetWindowText(hwnd)!r}")

    names = sys.argv[1:] or DEFAULT_NAMES
    bad = {}
    for name in names:
        summary = check_name(name)
        if summary:
            bad[name] = summary

    print("\n==============汇总=================")
    if bad:
        for name, summary in bad.items():
            print(f"  {name}：{summary}")
    else:
        print("  全部角色血蓝都能正常读取")


if __name__ == "__main__":
    main()
