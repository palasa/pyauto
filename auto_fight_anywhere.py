"""任意编队挂机：把多个游戏窗口按“队伍”分组挂机，每组由队长窗口驱动。

支持的编队（界面下拉里的同款预设）：
    5 人组 1 队（5 窗口）
    2 人组 1 队 × 2 队（4 窗口）
    2 人组 1 队 × 3 队（6 窗口）
    3 人组 1 队 × 2 队（6 窗口）
    每人 1 队 × 5 队（5 窗口）
    每人 1 队 × 6 队（6 窗口）

挂机逻辑与 money_kannabela.py 的多组思路一致，但把“固定双人一组”泛化成任意人数：
    1) 每组一条后台线程，组内第一个角色是队长：画面判定、走位、遇敌点击都以队长窗口为准；
    2) 组内其余角色只参与血魔监控（同队同屏，战斗结算一起走）；
    3) 所有会动鼠标的动作都先拿 fight_core.scene_lock：
       两组同时被系统传送时会互相抢鼠标，串行化后先被传送的一组先走回坎村门口并进战，
       另一组再开始移动；
    4) 每组独立的停止/暂停信号：某组血魔不足只暂停这一组，不影响其他组。

画面判定、血魔读取、走位、遇敌点击、传送恢复等公共部分都在 fight_core.py 里。
"""

import argparse
import threading
import time

import fight_core as core
import card_dropper
from fight_core import log

# 界面 / 命令行最多支持的窗口数
MAX_WINDOWS = 6

# 编队预设：(名称, 每队人数元组)
PARTY_PRESETS = (
    ("5人组1队（5窗口）", (5,)),
    ("2人组1队 × 2队（4窗口）", (2, 2)),
    ("2人组1队 × 3队（6窗口）", (2, 2, 2)),
    ("3人组1队 × 2队（6窗口）", (3, 3)),
    ("每人1队 × 5队（5窗口）", (1, 1, 1, 1, 1)),
    ("每人1队 × 6队（6窗口）", (1, 1, 1, 1, 1, 1)),
)

# 队伍编号用中文数字，写日志/弹窗时更好认
TEAM_LABELS = ("一", "二", "三", "四", "五", "六")


def preset_names() -> list:
    """返回所有编队预设的名称（给界面下拉用）。"""
    return [name for name, _ in PARTY_PRESETS]


def preset_sizes(preset_name) -> tuple | None:
    """按预设名称取每队人数元组；找不到返回 None。"""
    for name, sizes in PARTY_PRESETS:
        if name == preset_name:
            return sizes
    return None


def total_windows(sizes) -> int:
    """编队需要多少个窗口。"""
    return sum(int(size) for size in sizes)


def split_names(names, sizes) -> list:
    """把角色名列表按编队人数切开，返回 [[队1成员...], [队2成员...], ...]。

    :param names: 角色名序列，按顺序使用前 total_windows(sizes) 个
    :param sizes: 每队人数元组，例如 (2, 2) 表示两队各两人
    :raises ValueError: 人数不够、有空名字或名字重复
    """
    names = [str(name).strip() for name in names]
    names = [name for name in names if name]
    need = total_windows(sizes)
    if len(names) < need:
        raise ValueError(f"这个编队需要 {need} 个角色名，现在只填了 {len(names)} 个")
    names = names[:need]
    if len(set(names)) != len(names):
        duplicated = "、".join(sorted({name for name in names if names.count(name) > 1}))
        raise ValueError(f"角色名不能重复（同一个窗口不能同时当两个角色）：{duplicated}")

    parties = []
    start = 0
    for size in sizes:
        parties.append(names[start:start + int(size)])
        start += int(size)
    return parties


class Party:
    """一支挂机队伍：队长窗口驱动画面判定与走位，其余成员只监控血魔。

    :param label: 组标识（日志/界面区分用，如「一组」）
    :param member_names: 组内角色名列表，第一个是队长
    """

    def __init__(self, label, member_names):
        self.label = label
        self.member_names = [str(name).strip() for name in member_names]
        if not self.member_names:
            raise ValueError(f"{label} 没有任何成员")
        self.hwnds = []                  # 与 member_names 同序的窗口句柄
        self.leader_hwnd = None          # 队长窗口（画面判定/走位都用它）
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_reason = ""           # 自动暂停原因（血魔不足等）
        self.stage = core.STAGE_UNKNOWN  # 最近判定的画面阶段
        self.battle_count = 0            # 本组已完成的战斗次数
        self.route_index = 0             # 路线模式下本组当前走向的路线点下标
        self.shake_legs = None           # 本轮抖动路线（按段存放；None 表示还没生成）
        self.shake_leg_index = 0         # 当前这一段已经走到第几个点
        self.last_coord = None           # 上一次读到的坐标（随机传送的跳变判断基准）
        self.walk_home_target = None     # 被传送后要走回的原位置；None 表示没有未完成的回程
        self._settle_skip_logged = 0     # 已经打印过“本场不跳过”日志的战斗序号（防重复刷屏）
        self.thread = None
        self.last_error = ""

    # ---------- 成员与窗口 ----------

    @property
    def leader_name(self) -> str:
        """队长角色名。"""
        return self.member_names[0]

    def members(self) -> list:
        """返回 [(角色名, 窗口句柄), ...]，句柄未知时为 None。"""
        hwnds = self.hwnds or [None] * len(self.member_names)
        return list(zip(self.member_names, hwnds))

    def find_windows(self) -> list:
        """查找组内全部角色的窗口；返回没找到的角色名列表。"""
        missing = []
        self.hwnds = []
        for name in self.member_names:
            # 只认游戏客户端窗口：同名浏览器页面/登录器标题也含角色名，选错就全程读不到血蓝
            hwnd = core.find_game_window(name)
            self.hwnds.append(hwnd)
            if hwnd is None:
                missing.append(name)
        self.leader_hwnd = self.hwnds[0] if self.hwnds else None
        return missing

    def describe(self) -> str:
        """例：一组（申留真、李彩领）"""
        return f"{self.label}（{'、'.join(self.member_names)}）"

    # ---------- 血魔 ----------

    def check_safe(self) -> tuple:
        """逐窗口读取血魔并判断是否低于安全值，返回 (是否安全, 不安全说明)。

        整屏血蓝都没识别到（HUD 尚未刷新）按安全处理、下一轮重读，不误判为低血低蓝。
        """
        unsafe = []
        for name, hwnd in self.members():
            if hwnd is None:
                continue
            ok, detail = core.safe_state(hwnd, f"{self.label}/{name}")
            if not ok:
                unsafe.append(f"{name} {detail}")
        return (not unsafe), "；".join(unsafe)

    # ---------- 场景动作（全部串行化） ----------

    def _walk_back_to_center(self) -> None:
        """偏离中心点时的归位走位：与回村共用场景操作权，避免两组同时走位互相抢鼠标。"""
        if not core.acquire_scene_lock(self.stop_event, self.label, "归位走位"):
            return
        try:
            core.walk_back_to_center(self.leader_hwnd, self.label, self.stop_event, self.pause_event)
        finally:
            core.release_scene_lock()

    def _teleport_recover(self) -> None:
        """被系统传送后的回村恢复：全局串行，同一时刻只允许一组操作鼠标。

        本组取得场景操作权后一路走回坎村门口；回到门口若仍在等待画面，立即点一次遇敌并等
        进入战斗/结算，确认本组已经进战（不再需要用鼠标）后才放开操作权，让另一组被传送的
        队伍接着移动，避免两组同时走位互相抢鼠标把路线点乱。
        """
        if not core.acquire_scene_lock(self.stop_event, self.label, "回村走位"):
            return
        try:
            core.walk_back_to_village(self.leader_hwnd, self.label, self.stop_event, self.pause_event)
            if self.stop_event.is_set() or self.pause_event.is_set():
                return
            # 已走到门口但仍在等待画面：先点一次遇敌，等真的进战（或出结算）再放开鼠标
            if core.detect_stage(self.leader_hwnd) == core.STAGE_WAITING:
                core.activate_window(self.leader_hwnd)
                core.click_random_encounter(self.leader_hwnd, self.label)
                core.wait_for_stage(self.leader_hwnd, (core.STAGE_BATTLE, core.STAGE_SETTLEMENT),
                                    self.stop_event, core.ENCOUNTER_WAIT_TIMEOUT, self.pause_event)
        finally:
            core.release_scene_lock()

    def _encounter(self) -> None:
        """常规遇敌：短暂独占场景操作权后点一次场景，再等进战/出结算。"""
        if not core.acquire_scene_lock(self.stop_event, self.label, "点击遇敌"):
            return
        try:
            core.activate_window(self.leader_hwnd)
            clicked = core.click_random_encounter(self.leader_hwnd, self.label)
        finally:
            core.release_scene_lock()
        if not clicked:
            # 落点不在游戏窗口上（被别的程序盖住），本轮不等待，下一轮重新判定
            time.sleep(core.POLL_INTERVAL)
            return
        core.wait_for_stage(self.leader_hwnd, (core.STAGE_BATTLE, core.STAGE_SETTLEMENT),
                            self.stop_event, core.ENCOUNTER_WAIT_TIMEOUT, self.pause_event)

    def _handle_teleport(self, east, south) -> bool:
        """随机传送检测：坐标跳变过大时按设置自动走回原位置，或暂停本组等人工处理。

        :return: True 表示已经处理（调用方本轮直接 continue，不再走位/遇敌）
        """
        last = self.last_coord
        self.last_coord = (east, south)
        if not core.is_teleport_jump(last, (east, south)):
            return False

        log(f"[{self.label}] 坐标从 东 {last[0]} 南 {last[1]} 跳到 东 {east} 南 {south}"
            f"（{core.coord_distance(last, (east, south))} 格），判定为被系统随机传送", color="yellow")
        if core.TELEPORT_HANDLE == core.TELEPORT_MANUAL:
            self.pause_reason = (f"被随机传送（东 {east} 南 {south}），"
                                f"请手动走回 东 {last[0]} 南 {last[1]} 后点继续")
            log(f"[{self.label}] {self.pause_reason}", color="red")
            self.pause_event.set()
            return True

        # 记下要走回的原位置：回程中途遇敌会中断，但目标保留，下一轮接着走
        self.walk_home_target = last
        # 位置已经变了，之前生成的那条抖动路线作废，回到起点后重新生成
        self.shake_legs = None
        self.shake_leg_index = 0
        log(f"[{self.label}] 开始按「{core.WALK_BACK_PLAN}」方案走回原位置 东 {last[0]} 南 {last[1]}",
            color="green")
        self._walk_home()
        return True

    def _walk_home(self) -> bool:
        """有未完成的回程时按选定方案走一段。

        这段路上一进战斗就视为回程结束（走回任务完成），目标立刻清掉回到挂机循环；
        真正走不到（读不到坐标等）才保留目标，下一轮继续。

        :return: True 表示存在回程目标（无论本轮是否走完），调用方应 continue
        """
        target = self.walk_home_target
        if target is None:
            return False
        if not core.acquire_scene_lock(self.stop_event, self.label, "走回原位置"):
            return True
        progress = {}
        try:
            result = core.walk_back_by_plan(self.leader_hwnd, target, self.label,
                                            self.stop_event, self.pause_event,
                                            progress=progress)
        finally:
            core.release_scene_lock()
        if result == "arrived":
            self.walk_home_target = None
            # 遇敌提前结束时人物可能还没走到原位置，坐标基准要用当时读到的地方；
            # 连一次坐标都没读到就进战则把基准清空（下一次读到的坐标重新当基准），
            # 否则会把“其实没走动”误判成又被传送了一次
            self.last_coord = progress.get("loc")
            if self.last_coord is None:
                log(f"[{self.label}] 回程中遇敌（还没读到坐标），视为回程结束，回到挂机循环",
                    color="green")
            elif tuple(self.last_coord) != tuple(target):
                log(f"[{self.label}] 回程结束（遇敌），当前坐标 东 {self.last_coord[0]} "
                    f"南 {self.last_coord[1]}，回到挂机循环", color="green")
            else:
                log(f"[{self.label}] 已按「{core.WALK_BACK_PLAN}」方案走回原位置 "
                    f"东 {target[0]} 南 {target[1]}", color="green")
        elif result in ("paused", "stop"):
            pass
        else:
            log(f"[{self.label}] 本轮回程没走完（{result}），目标保留，下一轮接着走", color="yellow")
        return True

    def _settlement_done(self) -> None:
        """结算画面：按“每 N 次战斗跳过 M 次”的策略，决定点中心点跳过还是等它自动消失。"""
        if not core.should_skip_settlement(self.battle_count):
            if self._settle_skip_logged != self.battle_count:
                self._settle_skip_logged = self.battle_count
                log(f"[{self.label}] 本场结算不点击跳过，等结算画面自动消失"
                    f"（{core.settle_skip_text()}）", color="green")
            # 不抢鼠标，只等结算自己消失回到等待画面；超时就交回主循环重新判定
            core.wait_for_stage(self.leader_hwnd, (core.STAGE_WAITING,), self.stop_event,
                                core.SETTLEMENT_AUTO_TIMEOUT, self.pause_event)
            return

        log(f"[{self.label}] 进入结算画面，点击中心点快速跳过", color="green")
        if not core.acquire_scene_lock(self.stop_event, self.label, "点击结算"):
            return
        try:
            core.click_center(self.leader_hwnd, self.label, "结算点击")
        finally:
            core.release_scene_lock()
        core.wait_for_stage(self.leader_hwnd, (core.STAGE_WAITING,), self.stop_event,
                            core.SETTLEMENT_WAIT_TIMEOUT, self.pause_event)

    def _route_step(self) -> None:
        """路线模式走一步：朝当前路线点走，到了就切下一个点（每组各自记下标）。"""
        if not core.ROUTE_POINTS:
            log(f"[{self.label}] 路线模式没有配置坐标点，本组停止", color="red")
            self.stop_event.set()
            return

        target = core.ROUTE_POINTS[self.route_index % len(core.ROUTE_POINTS)]
        if core.TELEPORT_ENABLED:
            # 路线模式也先比一下跳变：被传送后离路线点会很远，先按设置走回/暂停
            loc = core.get_location(self.leader_hwnd)
            if loc is not None and self._handle_teleport(loc[0], loc[1]):
                return
        if self._walk_home():
            return
        if not core.acquire_scene_lock(self.stop_event, self.label, "路线走位"):
            return
        try:
            result = self._walk_route_leg(target)
        finally:
            core.release_scene_lock()

        if result in ("arrived", "limits"):
            if result == "limits":
                log(f"[{self.label}] 没能走到 东 {target[0]} 南 {target[1]}，先切下一个路线点", color="yellow")
            self.route_index = (self.route_index + 1) % len(core.ROUTE_POINTS)
            if self.route_index == 0:
                # 绕回起点：这一轮走完了，下一轮重新生成抖动路线
                self.shake_legs = None
                self.shake_leg_index = 0
                log(f"[{self.label}] 已回到起点，下一轮重新生成抖动路线", color="white")
            next_target = core.ROUTE_POINTS[self.route_index]
            log(f"[{self.label}] 下一个路线点（{self.route_index + 1}/{len(core.ROUTE_POINTS)}）："
                f"东 {next_target[0]} 南 {next_target[1]}", color="green")

    def _walk_route_leg(self, target) -> str:
        """走向当前路线点：抖动开启就按「这一轮开局生成好的抖动路线」走过去。

        一轮路线（A→B→C→…→A）只在离开起点那一刻生成一次，之后严格照这些点走；
        中途遇敌被打断会记住走到第几个点，下次接着走同一条路线；
        走完一整轮（回到起点）后才重新生成一条新的抖动路线。
        """
        if not core.ROUTE_SHAKE_ENABLED:
            return core.walk_to_point(self.leader_hwnd, target, self.label,
                                      self.stop_event, self.pause_event)
        if not self.shake_legs:
            self.shake_legs = core.build_shake_round(core.ROUTE_POINTS, core.ROUTE_SHAKE_RANGE)
            self.shake_leg_index = 0
            total = sum(len(leg) for leg in self.shake_legs)
            log(f"[{self.label}] 开始新一轮抖动路线（抖 {core.ROUTE_SHAKE_RANGE} 格）："
                f"从起点出发绕 {len(core.ROUTE_POINTS)} 个路线点，共 {total} 个点，"
                f"走完回到起点再重新生成", color="white")
        index = self.route_index % len(self.shake_legs)
        path = self.shake_legs[index]
        if not path:
            return "arrived"
        progress = {}
        result = core.walk_shake_path(self.leader_hwnd, path, self.label,
                                      self.stop_event, self.pause_event, progress,
                                      start_index=self.shake_leg_index)
        if progress.get("loc") is not None:
            self.last_coord = tuple(progress["loc"])
        if result == "arrived":
            self.shake_leg_index = 0
        else:
            self.shake_leg_index = int(progress.get("index") or self.shake_leg_index)
            if result == "failed":
                # 估算坐标没法读了，退回按坐标逐步走的直线方式兜底
                self.shake_leg_index = 0
                result = core.walk_to_point(self.leader_hwnd, target, self.label,
                                            self.stop_event, self.pause_event)
        return result

    # ---------- 主循环 ----------

    def _loop(self) -> None:
        """本组后台挂机主循环：按画面阶段调度 等待 -> 战斗 -> 结算 -> 等待。"""
        last_stage = None
        try:
            while not self.stop_event.is_set():
                # 暂停：原地等待（含血魔不足的自动暂停），恢复或收到停止信号后再继续
                if self.pause_event.is_set():
                    if not core.wait_while_paused(self.pause_event, self.stop_event, self.label):
                        break
                    last_stage = None      # 恢复后重新判定，避免把暂停前的阶段当成相邻阶段
                    continue

                stage = core.detect_stage(self.leader_hwnd, update_state=False)
                self.stage = stage
                # 一场战斗在「战斗画面 -> 结算画面」这一刻才算结束、记一次
                if stage == core.STAGE_SETTLEMENT and last_stage == core.STAGE_BATTLE:
                    self.battle_count += 1
                    log(f"[{self.label}] 战斗结束进入结算（本组已战斗 {self.battle_count} 次）", color="green")
                elif stage == core.STAGE_BATTLE and last_stage != core.STAGE_BATTLE:
                    log(f"[{self.label}] 进入战斗，等待战斗结束", color="green")
                last_stage = stage

                if stage == core.STAGE_WAITING:
                    # 进入等待画面先校验全组血魔：低于安全值只暂停本组，不影响其他组
                    ok, detail = self.check_safe()
                    if not ok:
                        log(f"[{self.label}] 状态不足，暂停本组：{detail}", color="red")
                        self.pause_reason = detail
                        self.pause_event.set()
                        continue

                    if core.WALK_MODE == core.MODE_ROUTE:
                        self._route_step()
                        continue

                    # 中心点模式：结算回到等待后先判断是否偏离中心点，偏离则归位，未偏离再点遇敌
                    loc = core.get_location(self.leader_hwnd)
                    if loc is None:
                        log(f"[{self.label}] 坐标读取失败，本轮跳过，下一轮重读", color="yellow")
                        continue
                    east, south = loc
                    log(f"[{self.label}] 当前坐标：东 {east} 南 {south}")
                    if self._handle_teleport(east, south):
                        continue
                    if self._walk_home():
                        continue
                    if core.WALK_BACK_PLAN == "坎村" and core.is_teleported(east, south):
                        log(f"[{self.label}] 坐标疑似被系统传送，开始走回坎村门口", color="yellow")
                        # 走位 + 门口遇敌全程独占鼠标，进战后才让另一组被传送的队伍开始移动
                        self._teleport_recover()
                        continue
                    if core.is_out_of_center(east, south):
                        log(f"[{self.label}] 偏离中心点范围，开始走回中心点", color="green")
                        self._walk_back_to_center()
                        continue
                    self._encounter()

                elif stage == core.STAGE_BATTLE:
                    # 战斗画面不做操作，等待结算画面出现
                    log(f"[{self.label}] 战斗中，等待结算画面", color="white")
                    core.wait_for_stage(self.leader_hwnd, (core.STAGE_SETTLEMENT, core.STAGE_WAITING),
                                        self.stop_event, core.BATTLE_WAIT_TIMEOUT, self.pause_event)

                elif stage == core.STAGE_SETTLEMENT:
                    self._settlement_done()

                else:
                    # 三态均未识别，短暂等待后重新判定
                    time.sleep(core.POLL_INTERVAL)
        except Exception as exc:     # 兜底：界面要能显示异常原因，线程不能静默死掉
            self.last_error = f"{self.label} 挂机循环异常退出：{exc}"
            log(self.last_error, color="red")

    # ---------- 控制 ----------

    def start(self) -> None:
        """启动本组后台挂机线程。"""
        self.stop_event.clear()
        self.pause_event.clear()
        self.pause_reason = ""
        self.stage = core.STAGE_UNKNOWN
        self.battle_count = 0
        self.route_index = 0
        self.last_coord = None
        self.walk_home_target = None
        self._settle_skip_logged = 0
        self.last_error = ""
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def pause(self, reason="") -> None:
        """暂停本组（reason 非空表示自动暂停的原因，显示在界面上）。"""
        self.pause_reason = reason
        self.pause_event.set()

    def resume(self) -> None:
        """继续本组。"""
        self.pause_reason = ""
        self.pause_event.clear()

    def stop(self) -> None:
        """停止本组（同时清掉暂停信号，避免线程卡在暂停等待里）。"""
        self.stop_event.set()
        self.pause_event.clear()

    def is_alive(self) -> bool:
        """本组线程是否还在运行。"""
        return self.thread is not None and self.thread.is_alive()


def _format_seconds(seconds) -> str:
    """把秒数格式化为 MM:SS（超过 1 小时则显示 HH:MM:SS）。"""
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    minutes, secs = divmod(seconds, 60)
    return f"{minutes:02d}:{secs:02d}"


class DiscardScheduler:
    """定时丢卡调度：脚本开始后 first_interval 秒执行第一轮，之后每 interval 秒一轮。

    每轮丢卡整轮独占场景操作权，因此各队挂机在丢卡期间不会跟丢卡抢鼠标。
    """

    def __init__(self, manager, first_interval=None, interval=None):
        self.manager = manager
        self.first_interval = float(
            card_dropper.DROP_FIRST_INTERVAL if first_interval is None else first_interval)
        self.interval = float(card_dropper.DROP_INTERVAL if interval is None else interval)
        self.stop_event = threading.Event()
        self.thread = None
        self.next_run = None

    def start(self) -> None:
        """启动调度线程（清空上一轮的魔力兜底值，避免沿用旧数据）。"""
        card_dropper.reset_mp_cache()
        self.stop_event.clear()
        self.next_run = time.time() + self.first_interval
        self.thread = threading.Thread(target=self._loop, name="定时丢卡", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """停止调度（若正在丢卡，等本轮收尾后退出，最多等 2 秒）。"""
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)

    def is_alive(self) -> bool:
        """调度线程是否还在运行。"""
        return self.thread is not None and self.thread.is_alive()

    def _loop(self) -> None:
        """按节奏触发丢卡轮次，并把倒计时/上一轮结果写进 manager.discard_status。"""
        first_text = _format_seconds(self.first_interval)
        interval_text = _format_seconds(self.interval)
        self.manager.discard_status = f"首次丢卡 {first_text} 后，之后每 {interval_text} 一轮"
        try:
            while not self.stop_event.is_set():
                remain = self.next_run - time.time()
                if remain > 0:
                    self.manager.discard_status = f"下次丢卡 {_format_seconds(remain)} 后"
                    self.stop_event.wait(min(1.0, remain))
                    continue

                # 用户暂停脚本时不丢卡：直接跳过本轮，把下一次排到一个周期之后
                if self.manager.paused_by_user.is_set():
                    self.manager.discard_status = "脚本已暂停，本轮跳过"
                    self.next_run = time.time() + self.interval
                    continue

                self.manager.discard_status = "丢卡中…"
                log("定时丢卡：开始本轮丢卡", color="yellow")
                summary = card_dropper.discard_round(self.manager.drop_targets(), self.stop_event)
                if self.stop_event.is_set():
                    break
                now = time.strftime("%H:%M:%S")
                page_note = "，翻页丢卡" if summary["page_turn"] else ""
                self.manager.discard_status = (f"上次丢卡 {now}：处理 {summary['windows']} 个窗口、"
                                               f"丢弃 {summary['success']} 格{page_note}")
                log(f"定时丢卡：本轮结束，处理 {summary['windows']} 个窗口，丢弃 {summary['success']} 格",
                    color="green")
                # 按固定周期推进；若一轮耗时超过周期，直接从现在起再算一个周期，避免连着补跑
                self.next_run += self.interval
                if self.next_run <= time.time():
                    self.next_run = time.time() + self.interval
        except Exception as exc:     # 兜底：丢卡线程不能静默死掉，原因写进界面状态
            log(f"定时丢卡线程异常退出：{exc}", color="red")
            self.manager.discard_status = f"丢卡异常：{exc}"


class FightManager:
    """多组挂机的总控：按编队建组、查窗口、准备小地图、统一启停。"""

    def __init__(self, parties):
        self.parties = list(parties)
        if not self.parties:
            raise ValueError("至少要有一个队伍")
        self.stop_event = threading.Event()          # 管理器级停止信号（定时丢卡用它及时退出）
        self.paused_by_user = threading.Event()      # 用户点了「暂停」：丢卡本轮直接跳过
        self.discard_scheduler = None                # 定时丢卡调度器（未启用时为 None）
        self.discard_enabled = False                 # 本轮是否启用定时丢卡
        self.discard_status = "未启用"               # 界面显示的丢卡状态

    @classmethod
    def from_names(cls, names, sizes) -> "FightManager":
        """按角色名列表和每队人数建组。

        :raises ValueError: 名字数量不够 / 空名 / 重名
        """
        groups = split_names(names, sizes)
        parties = [Party(f"{TEAM_LABELS[index]}组" if len(groups) > 1 else "队伍",
                         members)
                   for index, members in enumerate(groups)]
        return cls(parties)

    # ---------- 启动准备 ----------

    def find_windows(self) -> list:
        """查找所有角色窗口；返回没找到的角色名列表（由调用方决定怎么提示）。"""
        missing = []
        for party in self.parties:
            missing.extend(party.find_windows())
        return missing

    def prepare(self) -> None:
        """逐组准备：队长窗口激活 + 确保小地图打开 + 能读到坐标；成员只确认窗口存在。

        :raises core.SetupError: 任一环节失败，消息直接给用户看
        """
        for party in self.parties:
            if party.leader_hwnd is None:
                raise core.SetupError(f"{party.label} 的队长窗口「{party.leader_name}」不存在")
            missing_members = [name for name, hwnd in party.members() if hwnd is None]
            if missing_members:
                raise core.SetupError(
                    f"{party.label} 找不到这些角色的窗口：{'、'.join(missing_members)}")

            log(f"[{party.label}] 准备队长窗口：{party.leader_name}", color="green")
            try:
                core.prepare_window(party.leader_name, ensure_minimap=True)
            except core.SetupError as exc:
                raise core.SetupError(f"{party.label}（队长 {party.leader_name}）：{exc}")

            loc = core.get_location(party.leader_hwnd)
            if loc is None:
                raise core.SetupError(f"{party.label}（队长 {party.leader_name}）读不到坐标")

            if core.WALK_MODE == core.MODE_ROUTE:
                route_text = " → ".join(f"({e},{s})" for e, s in core.ROUTE_POINTS)
                log(f"[{party.label}] 走动模式：路线模式，路线循环 {route_text} → 回到第一个点",
                    color="green")
            else:
                low, high = core.random_walk_range()
                log(f"[{party.label}] 走动模式：中心点模式，中心点 东 {core.CENTER_POSITION[0]} "
                    f"南 {core.CENTER_POSITION[1]}，允许范围 东 {low[0]}~{high[0]} "
                    f"南 {low[1]}~{high[1]}", color="green")
            log(f"[{party.label}] 起点坐标：东 {loc[0]} 南 {loc[1]}", color="green")

        log(f"安全血魔：生命 {core.HP_SAFE_VALUE}、魔法 {core.MP_SAFE_VALUE}（0 表示不检查）",
            color="green")

    # ---------- 控制 ----------

    def start(self, enable_discard: bool = False,
              discard_first=None, discard_interval=None) -> None:
        """启动所有组的挂机线程；enable_discard 为 True 时同时启动定时丢卡。

        :param discard_first: 首次丢卡延迟（秒）；None 表示用默认 600 秒
        :param discard_interval: 丢卡间隔（秒）；None 表示用默认 300 秒
        """
        self.stop_event.clear()
        core.reset_hp_mp_cache()          # 新一轮从零比较血蓝波动，不沿用上一轮的值
        log(f"结算跳过策略：{core.settle_skip_text()}")
        log(f"随机传送设置：{core.teleport_text()}")
        self.discard_enabled = bool(enable_discard)
        for party in self.parties:
            party.start()
        if self.discard_enabled:
            self.start_discard_scheduler(discard_first, discard_interval)
        else:
            self.discard_status = "未启用"

    def start_discard_scheduler(self, first_interval=None, interval=None) -> None:
        """启动定时丢卡：默认脚本开始 10 分钟后首次，之后每 5 分钟一轮。"""
        if self.discard_scheduler is not None and self.discard_scheduler.is_alive():
            return
        self.discard_enabled = True
        self.discard_scheduler = DiscardScheduler(self, first_interval, interval)
        self.discard_scheduler.start()
        log(f"定时丢卡已启动：首次在 {_format_seconds(self.discard_scheduler.first_interval)} 后执行，"
            f"之后每 {_format_seconds(self.discard_scheduler.interval)} 一轮", color="green")

    def drop_targets(self) -> list:
        """丢卡目标：所有已找到窗口的角色 [(组标识, 角色名, 窗口句柄), ...]。"""
        return [(label, name, hwnd) for label, name, hwnd in self.windows() if hwnd is not None]

    def pause(self, reason="") -> None:
        """暂停所有组（用户暂停时丢卡也跳过，避免暂停脚本还去抢鼠标开背包）。"""
        self.paused_by_user.set()
        for party in self.parties:
            party.pause(reason)

    def resume(self) -> None:
        """继续所有组（同时允许定时丢卡继续按节奏执行）。"""
        self.paused_by_user.clear()
        for party in self.parties:
            party.resume()

    def stop(self) -> None:
        """停止所有组与定时丢卡。"""
        self.stop_event.set()
        if self.discard_scheduler is not None:
            self.discard_scheduler.stop()
            self.discard_scheduler = None
            self.discard_status = "已停止"
        for party in self.parties:
            party.stop()

    def wait(self, timeout: float | None = None) -> None:
        """等待所有组线程结束（Ctrl+C / 停止后收尾用）。"""
        for party in self.parties:
            if party.thread is not None:
                party.thread.join(timeout)

    def alive_parties(self) -> list:
        """仍在运行的组。"""
        return [party for party in self.parties if party.is_alive()]

    def total_battles(self) -> int:
        """所有组累计完成的战斗次数。"""
        return sum(party.battle_count for party in self.parties)

    def paused_parties(self) -> list:
        """处于暂停状态的组。"""
        return [party for party in self.parties if party.pause_event.is_set()]

    def windows(self) -> list:
        """返回 [(组标识, 角色名, 窗口句柄), ...]（界面的血魔表用）。"""
        rows = []
        for party in self.parties:
            for name, hwnd in party.members():
                rows.append((party.label, name, hwnd))
        return rows


def _parse_sizes(text) -> tuple:
    """把 "2,2" / "5" 解析成每队人数元组。"""
    parts = [part.strip() for part in str(text).replace("，", ",").split(",") if part.strip()]
    if not parts:
        raise ValueError("编队人数不能为空，例如 --sizes 2,2")
    sizes = []
    for part in parts:
        if not part.isdigit() or int(part) <= 0:
            raise ValueError(f"每队人数必须是正整数：{part}")
        sizes.append(int(part))
    if total_windows(sizes) > MAX_WINDOWS:
        raise ValueError(f"最多支持 {MAX_WINDOWS} 个窗口，当前编队需要 {total_windows(sizes)} 个")
    return tuple(sizes)


def _parse_route_point(text):
    """"20,31" 解析成 (东, 南)；格式不对抛 ValueError。"""
    parts = [p for p in str(text).replace(",", " ").replace("，", " ").split() if p]
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"路线点格式不对：{text}（应写成 东,南，例如 20,31）")
    return int(parts[0]), int(parts[1])


def _parse_args():
    """解析命令行参数：角色名、编队、中心点/范围、走动模式与路线点、安全血魔。"""
    parser = argparse.ArgumentParser(
        description="任意编队挂机：把多个游戏窗口按队伍分组，各自组队遇敌（队长窗口驱动）"
    )
    parser.add_argument("--names", nargs="+", required=True,
                        help="所有角色名，按顺序组成队伍，例如 --names 申留真 李彩领 Lia 申侑娜")
    parser.add_argument("--sizes", default="2,2",
                        help="每队人数，逗号分隔，例如 5（5人1队）/ 2,2（2人2队）/ 1,1,1,1,1")
    parser.add_argument("--mode", choices=(core.MODE_CENTER, core.MODE_ROUTE), default=core.MODE_CENTER,
                        help="走动模式：center 中心点范围（默认）/ route 路线循环")
    parser.add_argument("--center", nargs=2, type=int, metavar=("EAST", "SOUTH"),
                        help=f"中心点坐标，默认 {core.CENTER_POSITION[0]} {core.CENTER_POSITION[1]}")
    parser.add_argument("--range", dest="move_range", type=int,
                        help=f"中心点模式下允许偏离的范围，默认 {core.RANDOM_MOVE_SIZE}")
    parser.add_argument("--route", nargs="+", metavar="东,南",
                        help="路线模式的坐标点，按顺序循环，至少 2 个，例如 --route 20,31 26,31")
    parser.add_argument("--shake", dest="shake", action="store_true",
                        help="路线模式开启抖动走位（把直线逐点随机偏移后再走过去）")
    parser.add_argument("--shake-range", dest="shake_range", type=int,
                        default=core.ROUTE_SHAKE_RANGE,
                        help=f"抖动格数 1~{core.ROUTE_SHAKE_MAX_RANGE}，默认 {core.ROUTE_SHAKE_RANGE}")
    parser.add_argument("--hp-safe", dest="hp_safe", type=int,
                        help=f"生命安全值，低于它暂停本组，默认 {core.HP_SAFE_VALUE}（0 表示不检查）")
    parser.add_argument("--mp-safe", dest="mp_safe", type=int,
                        help=f"魔法安全值，低于它暂停本组，默认 {core.MP_SAFE_VALUE}（0 表示不检查）")
    parser.add_argument("--discard", action="store_true",
                        help="启用定时丢卡（默认不启用）")
    parser.add_argument("--no-settle-skip", dest="settle_skip", action="store_false",
                        help="结算画面一律不点击，等它自动消失（默认每 N 次战斗跳过 M 次）")
    parser.add_argument("--settle-every", dest="settle_every", type=int, default=core.SETTLE_SKIP_EVERY,
                        help=f"每几次战斗为一轮，默认 {core.SETTLE_SKIP_EVERY}")
    parser.add_argument("--settle-times", dest="settle_times", type=int, default=core.SETTLE_SKIP_TIMES,
                        help=f"每轮里点击跳过结算的次数，默认 {core.SETTLE_SKIP_TIMES}")
    parser.set_defaults(settle_skip=True)
    parser.add_argument("--teleport", dest="teleport", action="store_true",
                        help="该挂机点会有随机传送（默认没有，不做坐标跳变判断）")
    parser.add_argument("--teleport-handle", dest="teleport_handle",
                        choices=(core.TELEPORT_AUTO, core.TELEPORT_MANUAL),
                        default=core.TELEPORT_AUTO,
                        help="被随机传送后的处理：auto 自动走回原位置（默认）/ manual 暂停等人工")
    parser.add_argument("--walk-back-plan", dest="walk_back_plan",
                        choices=core.WALK_BACK_PLAN_OPTIONS, default=core.WALK_BACK_PLAN,
                        help="被传送后走回原位置的方案（默认坎村，走法同 money_kannabela.py）")
    parser.add_argument("--discard-first", dest="discard_first", type=float,
                        default=card_dropper.DROP_FIRST_INTERVAL / 60,
                        help="首次丢卡时间，单位分钟，默认 10（按脚本开始计时）")
    parser.add_argument("--discard-every", dest="discard_every", type=float,
                        default=card_dropper.DROP_INTERVAL / 60,
                        help="丢卡间隔，单位分钟，默认 5")
    args = parser.parse_args()
    if args.discard_first <= 0 or args.discard_every <= 0:
        parser.error("首次丢卡时间与丢卡间隔都必须是大于 0 的分钟数")
    if args.settle_every < 1:
        parser.error("--settle-every 至少为 1")
    if args.settle_times < 0 or (args.settle_skip and args.settle_times > args.settle_every):
        parser.error("--settle-times 不能为负，且不能大于 --settle-every")
    return args


def main() -> bool:
    """命令行入口：准备所有窗口 -> 启动各组挂机 -> 直到 Ctrl+C 或全部组结束。"""
    print("==============脚本开始=================", flush=True)
    args = _parse_args()

    try:
        sizes = _parse_sizes(args.sizes)
        route_points = None
        if args.route:
            route_points = [_parse_route_point(text) for text in args.route]
        core.configure(center=args.center, move_range=args.move_range,
                       hp_safe=args.hp_safe, mp_safe=args.mp_safe,
                       mode=args.mode, route_points=route_points,
                       skip_settle=args.settle_skip, skip_every=args.settle_every,
                       skip_times=args.settle_times, teleport=args.teleport,
                       teleport_handle=args.teleport_handle,
                       walk_back_plan=args.walk_back_plan,
                       shake=args.shake, shake_range=args.shake_range)
        manager = FightManager.from_names(args.names, sizes)
    except (ValueError, core.SetupError) as exc:
        log(f"{exc}，脚本退出", color="red")
        return False

    for party in manager.parties:
        log(f"[{party.label}] 队伍成员：{'、'.join(party.member_names)}（队长 {party.leader_name}）",
            color="green")

    missing = manager.find_windows()
    if missing:
        log(f"找不到这些角色的窗口：{'、'.join(missing)}，脚本退出", color="red")
        return False

    try:
        manager.prepare()
    except core.SetupError as exc:
        log(f"{exc}，脚本退出", color="red")
        return False

    manager.start(enable_discard=args.discard,
                  discard_first=args.discard_first * 60,
                  discard_interval=args.discard_every * 60)
    try:
        while manager.alive_parties():
            time.sleep(core.POLL_INTERVAL)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，停止所有组", color="yellow")
        manager.stop()
        manager.wait(timeout=5)
    finally:
        manager.stop()

    total = manager.total_battles()
    log(f"挂机已停止（全部队伍共战斗 {total} 次）", color="yellow")
    return True


if __name__ == "__main__":
    main()
