"""从迷宫入口一路走到迷宫出口（按 mazes.py 里 kannabela 的拐点坐标依次走位）。

用法示例：
    python wallout_maze.py --name 青葉モカ
    python wallout_maze.py                 # 只开着一个游戏窗口时自动选它
    python wallout_maze.py --dry-run       # 只打印路线，不动鼠标键盘

判定规则：先读当前坐标，只有当前坐标正好等于 kannabela 的第一个坐标
（迷宫入口）时才开始走；否则提示当前坐标与入口坐标后退出（加 --wait-start 则原地等人物走到入口）。

走位复用 fight_core.walk_to_point：每走一步都重读坐标，走到拐点就换下一个点，一直走到最后一个点。
迷宫里不会遇敌，所以这里不做战斗/结算判定。
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from threading import Event

import fight_core as core
import mazes
from window_utils import find_game_windows

# 迷宫拐点坐标列表（东, 南），第一个点为迷宫入口，最后一个点为出口
MAZE_PATH = mazes.kannabela

# 同一个路径点允许重试的次数（读坐标失败 / 步数用尽才算一次）
POINT_MAX_ATTEMPTS = 3
# 到入口等待时，两次读坐标之间的间隔
START_POLL_INTERVAL = 1.0
# 读坐标失败时重读的次数与间隔
LOCATION_READ_ATTEMPTS = 3
LOCATION_RETRY_DELAY = 0.5
# 某个路径点没走到时的重试间隔
RETRY_DELAY = 1.0


def _point_text(point) -> str:
    """把坐标写成「东 6 南 8」的形式。"""
    return f"东 {point[0]} 南 {point[1]}"


def _same_point(loc, target, tolerance: int) -> bool:
    """坐标 loc 是否等于目标（允许各轴偏差不超过 tolerance）。"""
    return abs(loc[0] - target[0]) <= tolerance and abs(loc[1] - target[1]) <= tolerance


def _leg_distance(start, target) -> int:
    """两拐点之间的步数（曼哈顿距离）。"""
    return abs(target[0] - start[0]) + abs(target[1] - start[1])


def print_plan(tolerance: int) -> None:
    """打印将要走的整条路线，便于核对坐标列表。"""
    total = 0
    print(f"迷宫路径共 {len(MAZE_PATH)} 个拐点（入口 {_point_text(MAZE_PATH[0])}"
          f"，出口 {_point_text(MAZE_PATH[-1])}），到点容差 {tolerance} 格")
    for index, target in enumerate(MAZE_PATH[1:], start=1):
        distance = _leg_distance(MAZE_PATH[index - 1], target)
        total += distance
        print(f"  第 {index:>2}/{len(MAZE_PATH) - 1} 段："
              f"{_point_text(MAZE_PATH[index - 1])} -> {_point_text(target)}，约 {distance} 格")
    print(f"合计约 {total} 格；直线段若遇到拐弯请核对 mazes.py 的坐标顺序")


def read_location(hwnd, attempts: int = LOCATION_READ_ATTEMPTS):
    """读坐标，读不到时短间隔重读；仍失败返回 None。"""
    for attempt in range(attempts):
        loc = core.get_location(hwnd)
        if loc is not None:
            return loc
        if attempt < attempts - 1:
            time.sleep(LOCATION_RETRY_DELAY)
    return None


def wait_until_start(hwnd, label, stop_event, tolerance: int, timeout: float) -> bool:
    """在入口外等人物走到迷宫入口点；timeout 为 0 表示一直等。"""
    core.log(f"[{label}] 等待人物走到迷宫入口 {_point_text(MAZE_PATH[0])}"
             f"（Ctrl+C 可中止）", color="yellow")
    started = time.time()
    last_text = ""
    while not stop_event.is_set():
        if timeout > 0 and time.time() - started > timeout:
            core.log(f"[{label}] 等待入口超时（{timeout:.0f} 秒），先退出", color="yellow")
            return False
        loc = read_location(hwnd, attempts=1)
        if loc is None:
            time.sleep(START_POLL_INTERVAL)
            continue
        text = f"东 {loc[0]} 南 {loc[1]}"
        if _same_point(loc, MAZE_PATH[0], tolerance):
            core.log(f"[{label}] 已到迷宫入口：{text}，开始走迷宫", color="green")
            return True
        if text != last_text:
            core.log(f"[{label}] 当前坐标：{text}（入口 {_point_text(MAZE_PATH[0])}）", color="white")
            last_text = text
        time.sleep(START_POLL_INTERVAL)
    return False


def walk_waypoint(hwnd, target, index, total, label, stop_event) -> bool:
    """走到第 index 个路径点，读坐标失败或步数用尽时重走这一小段。

    :return: True 走到；False 走不到或被停止
    """
    attempts = 0
    while not stop_event.is_set():
        result = core.walk_to_point(hwnd, target, label, stop_event)

        if result == "arrived":
            return True

        if result in ("stop", "paused"):
            return False

        if result == "left":
            # 迷宫内不该发生（画面意外离开场景），直接停下提示，避免乱点
            core.log(f"[{label}] 走位时画面意外离开场景（left），"
                     f"第 {index}/{total} 个路径点 {_point_text(target)} 未走到，先退出", color="red")
            return False

        attempts += 1
        if attempts >= POINT_MAX_ATTEMPTS:
            core.log(f"[{label}] 第 {index}/{total} 个路径点 {_point_text(target)} "
                     f"重试 {attempts} 次仍未走到（{result}），先退出", color="red")
            return False
        core.log(f"[{label}] 第 {index}/{total} 个路径点这一轮没走到（{result}），"
                 f"第 {attempts + 1} 次重试", color="yellow")
        time.sleep(RETRY_DELAY)

    return False


def run_maze(hwnd, label, stop_event, tolerance: int, wait_start: bool,
             wait_start_timeout: float) -> int:
    """检查入口坐标 -> 依次走完所有路径点。返回进程退出码。"""
    loc = read_location(hwnd)
    if loc is None:
        core.log(f"[{label}] 读不到人物坐标：请确认小地图与坐标 HUD 已显示后重试", color="red")
        return 1

    start_point = MAZE_PATH[0]
    if not _same_point(loc, start_point, tolerance):
        core.log(f"[{label}] 当前坐标 {_point_text(loc)} 不是迷宫入口 "
                 f"{_point_text(start_point)}，不开始走迷宫", color="yellow")
        if not wait_start:
            core.log(f"[{label}] 请先把人物走到迷宫入口再运行，"
                     f"或加 --wait-start 让脚本原地等", color="yellow")
            return 1
        if not wait_until_start(hwnd, label, stop_event, tolerance, wait_start_timeout):
            return 1

    started = time.time()
    total = len(MAZE_PATH) - 1
    core.log(f"[{label}] 从入口 {_point_text(MAZE_PATH[0])} 开始，共 {total} 段", color="green")

    for index in range(1, len(MAZE_PATH)):
        if stop_event.is_set():
            return 1
        target = MAZE_PATH[index]
        core.log(f"[{label}] 前往第 {index}/{total} 个路径点 {_point_text(target)}", color="white")
        if not walk_waypoint(hwnd, target, index, total, label, stop_event):
            return 1

    loc = read_location(hwnd)
    elapsed = time.time() - started
    if loc is None:
        core.log(f"[{label}] 迷宫走完（用时 {elapsed:.0f} 秒），但最后没读到坐标，"
                 f"请目视确认在出口 {_point_text(MAZE_PATH[-1])}", color="yellow")
    else:
        core.log(f"[{label}] 迷宫走完，当前坐标 {_point_text(loc)}"
                 f"（出口 {_point_text(MAZE_PATH[-1])}），用时 {elapsed:.0f} 秒", color="green")
    return 0


def resolve_window_name(name) -> str:
    """确定角色名：指定了就用指定的，否则要求场上只有一个游戏窗口。"""
    if name:
        return name
    windows = find_game_windows()
    if len(windows) == 1:
        title_name = windows[0][1]
        if title_name:
            return title_name
    if not windows:
        raise core.SetupError("没找到游戏窗口，请确认游戏已启动")
    names = "、".join(title_name or "(无名字)" for _hwnd, title_name in windows)
    raise core.SetupError(f"检测到多个游戏窗口（{names}），请用 --name 指定角色名")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按 mazes.py 的 kannabela 坐标走出迷宫")
    parser.add_argument("--name", "-n", default=None,
                        help="角色名（窗口标题「--」后面的名字）；只有一个游戏窗口时可省略")
    parser.add_argument("--tolerance", "-t", type=int, default=0,
                        help="到点容差（格），默认 0 表示必须正好走到拐点坐标")
    parser.add_argument("--wait-start", action="store_true",
                        help="当前不在迷宫入口时不退出，原地等人物走到入口再开始")
    parser.add_argument("--wait-start-timeout", type=float, default=0.0,
                        help="等入口的最长时间（秒），0 表示一直等")
    parser.add_argument("--dry-run", action="store_true", help="只打印路线，不动游戏窗口")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    print("==============脚本开始=================", flush=True)
    if args.tolerance < 0:
        core.log("到达容差不能为负数", color="red")
        return 2

    print_plan(args.tolerance)
    if args.dry_run:
        return 0

    # 迷宫拐点必须精确落在坐标上，容差统一交给 walk_to_point 判断
    core.ROUTE_REACH_TOLERANCE = args.tolerance

    try:
        name = resolve_window_name(args.name)
        hwnd, label = core.prepare_window(name, ensure_minimap=True)
    except core.SetupError as exc:
        core.log(str(exc), color="red")
        return 2

    stop_event = Event()
    try:
        return run_maze(hwnd, label, stop_event, args.tolerance,
                        args.wait_start, args.wait_start_timeout)
    except KeyboardInterrupt:
        stop_event.set()
        core.log("收到 Ctrl+C，停止走迷宫", color="yellow")
        return 1
    finally:
        stop_event.set()
        core.log(f"脚本结束（{datetime.now().strftime('%H:%M:%S')}）", color="white")


if __name__ == "__main__":
    sys.exit(main())
