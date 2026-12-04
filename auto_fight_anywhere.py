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
    4) 每组独立的停止/暂停信号：某组血魔不足只暂停这一组，不影响其他组；
    5) 坐标只在等待画面读得到，所以每 N 场战斗重新定位一次（真实读数），
       中间的场次用「上次坐标 + 每次走位点击走了几格」推算当前位置并按推算值行动，
       下次真实定位时比对、有偏差以实际坐标为准；路线模式下每到一个路线点都强制定位。
       暂停期间人物可能被人手动挪过，所以「继续执行」会先把坐标基准作废，恢复后
       第一次定位只认实际画面，不会把手动走回来的位置误判成又被随机传送了。

画面判定、血魔读取、走位、遇敌点击、传送恢复等公共部分都在 fight_core.py 里。
"""

import argparse
import random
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

# 自动料理/血瓶的执行结果（见 Party._try_auto_items）
ITEM_OK = "ok"            # 补回来了
ITEM_UNSAFE = "unsafe"    # 真试过了还是不够 → 暂停等人工
ITEM_RETRY = "retry"      # 这次没补上（背包没打开/画面没稳/抢不到操作权）→ 稍后再试
ITEM_IDLE = "idle"        # 战斗画面或没勾自动补给 → 本轮不动作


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
        self.battle_count = 0            # 本组已完成的战斗次数（总数，界面/日志用）
        # 每个角色各自的战斗次数：同队成员一起打，所以同组内通常同步增长；
        # 「按角色计场次丢卡」用它判断某个角色是否该丢卡了
        self.battle_counts = {name: 0 for name in self.member_names}
        self.battles_since_locate = 0    # 距上次真实定位又进入了几场战斗：到 LOCATE_EVERY 就重新定位
        self._in_battle = False          # 当前是否已经在战斗画面里（同一场只计一次，画面抖动不重复计）
        self.route_index = 0             # 路线模式下本组当前走向的路线点下标
        self._node_located_index = None  # 这个路线点是不是已经定位过（同一个点只定位一次）
        self.shake_legs = None           # 本轮抖动路线（按段存放；None 表示还没生成）
        self.shake_leg_index = 0         # 当前这一段已经走到第几个点
        self.last_coord = None           # 上一次读到的真实坐标（随机传送的跳变判断基准）
        self.est_coord = None            # 推算的当前坐标：上次真实坐标 + 之后的走位偏移
        self.walk_home_target = None     # 被传送后要走回的原位置；None 表示没有未完成的回程
        self.center_miss = 0             # 中心点模式：连续几次走位都没进战斗
        self.center_returning = False    # 中心点模式：正在走回中心点（走到位后要强制定位核对一次）
        # 开局时测得「角色离中心点几格」：> 端点容差就先走回中心点，再开始随机走动
        self.center_start_gap = None
        self.center_path = []            # 中心点模式：预生成的走动路径（每项是一个坐标，相邻差一格）
        self.center_path_index = 0       # 这条路径已经走到第几步
        self.hold_for_discard = threading.Event()  # 本组正在被丢卡：暂停一切鼠标动作，让画面回到等待
        # 自动叠碎片：{角色名: 这一角色下一次该叠碎片的战斗场次}
        # （打满场次后不在当场叠，而是等它「下一场战斗」开始时再输入 /0）
        self.next_stack = {name: 0 for name in self.member_names}
        self._settle_clicked_count = None   # 当前在处理的结算属于第几场战斗
        self._settle_attempts = 0           # 这一场结算已经点了几次方向点（点不动就再点，最多几次）
        self._settle_checked = False         # 这一场结算点之前是否已查过血魔
        # 战斗中血魔不足时「押后到结算后再补」的记账：{"since": 秒, "detail": 原因}
        # （战斗里开不了背包，当场暂停就永远补不上；先记账，脱战后补，补不上才暂停）
        self._item_debt = None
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

    def check_safe(self, stage=None, quick=False) -> tuple:
        """逐窗口读取血魔并判断是否低于安全值，返回 (是否安全, 不安全说明)。

        整屏血蓝都没识别到（HUD 尚未刷新）按安全处理、下一轮重读，不误判为低血低蓝。

        :param stage: 当前画面阶段；战斗画面的血蓝 HUD 位置不同，要按阶段读
        :param quick: 只读一次不复核，用于结算画面“点之前先查一眼”
        """
        unsafe = []
        for name, hwnd in self.members():
            if hwnd is None:
                continue
            ok, detail = core.safe_state(hwnd, f"{self.label}/{name}", stage, quick=quick)
            if not ok:
                unsafe.append(f"{name} {detail}")
        return (not unsafe), "；".join(unsafe)

    def _defer_item_fix(self, stage, detail, window=None, why="") -> bool:
        """血魔不足但补给还没能执行：先不暂停，在窗口时间内再试一次。

        两种情况共用这笔账：
        - 战斗中不足：背包开不了，等这场打完、结算画面消失后再补（窗口 AUTO_ITEM_DEFER_TIMEOUT）；
        - 该补却一次没补上（背包没打开/画面没停稳/别人占着操作权）：稍后重试
          （窗口 AUTO_ITEM_RETRY_TIMEOUT），别因为一次按键没生效就把整组停掉。

        :return: True 表示这次先押后（不暂停）；False 表示不能再等，按不足暂停
        """
        if not (core.AUTO_FOOD or core.AUTO_POTION):
            return False
        now = time.time()
        limit = core.AUTO_ITEM_DEFER_TIMEOUT if window is None else window
        if self._item_debt is None:
            self._item_debt = {"since": now, "detail": detail}
        # 两种窗口各记各的起点：战斗里押后 180 秒的账，不该把「刚才一次开包没成功」的
        # 30 秒重试窗口直接耗光（否则一场久战后第一次开包失败就立刻暂停，正是用户报的现象）
        key = "since" if window is None else "retry_since"
        if key not in self._item_debt:
            self._item_debt[key] = now
            log(f"[{self.label}] 血魔不足（{detail}），先不暂停：{why}"
                f"（{int(limit)} 秒内补不上再暂停）", color="yellow")
            return True
        waited = now - self._item_debt[key]
        if waited > limit:
            log(f"[{self.label}] 已经等了 {int(waited)} 秒还没补上，不能再押后，"
                f"按「{detail}」暂停本组", color="red")
            return False
        return True

    def _guard_safe(self, stage=None, quick=False) -> bool:
        """安全值检查：低于阈值先试着吃料理/喝血瓶，补不上才暂停本组并返回 False。

        勾了自动料理/血瓶时：先按「谁真的缺」开持有者的包补一口再复核血魔。
        - 战斗画面补不了（开不了背包）：这次不足只记账、不暂停，等结算画面消失后再补；
        - 该补却一次没补上（背包没打开等）：30 秒内重试，不是立刻暂停；
        - 真吃过了还是不够（或根本没得吃）才暂停。
        """
        ok, detail = self.check_safe(stage, quick=quick)
        if ok:
            if self._item_debt is not None:
                log(f"[{self.label}] 血魔已回到安全线以上，之前欠的那口不用再补",
                    color="green")
                self._item_debt = None
            return True
        status = self._try_auto_items(stage)
        if status == ITEM_OK:
            log(f"[{self.label}] 用过料理/血瓶后血魔回到安全线以上，继续挂机", color="green")
            self._item_debt = None
            return True
        if status == ITEM_IDLE:
            # 战斗画面开不了背包 / 没勾自动补给：战斗中先挂账，其余画面按不足暂停
            if self._defer_item_fix(
                    stage, detail,
                    why="等这场打完、结算画面消失后自动补料理/血瓶"):
                return False
        elif status == ITEM_RETRY:
            if self._defer_item_fix(
                    stage, detail, window=core.AUTO_ITEM_RETRY_TIMEOUT,
                    why="背包还没打开/画面还没停稳，稍后重试"):
                return False
        log(f"[{self.label}] 状态不足，立刻暂停本组：{detail}", color="red")
        self.pause_reason = detail
        self.pause_event.set()
        return False

    def _member_needs(self, stage=None) -> dict:
        """逐个读本组角色的血魔，返回 {"food": [角色名...], "potion": [角色名...]}。

        料理补魔法：只要进了「自动吃料理」，魔法低于*补魔魔法*的人都要吃一遍
        （补魔魔法填 0 时就等于最低魔法）；血瓶补生命：生命低于生命安全值的人才喝。
        某一项这次没读到就当«这项不缺»（宁可这轮不喂，也不对着满血满蓝乱点背包）。
        顺手打一行日志，方便事后核对「到底谁缺、缺多少」。
        """
        needs = {"food": [], "potion": []}
        refill_mp = core.mp_refill_value()
        brief = []
        for name, hwnd in self.members():
            if hwnd is None:
                continue
            hp_pair, mp_pair = core.read_hp_mp_values(hwnd, stage)
            hp_txt = f"{hp_pair[0]}/{hp_pair[1]}" if hp_pair else "?"
            mp_txt = f"{mp_pair[0]}/{mp_pair[1]}" if mp_pair else "?"
            brief.append(f"{name} HP {hp_txt} MP {mp_txt}")
            if core.AUTO_POTION and hp_pair and core.HP_SAFE_VALUE > 0 \
                    and hp_pair[0] < core.HP_SAFE_VALUE:
                needs["potion"].append(name)
            if core.AUTO_FOOD and mp_pair and refill_mp > 0 \
                    and mp_pair[0] < refill_mp:
                needs["food"].append(name)
        log(f"[{self.label}] 血魔读数（生命安全值 {core.HP_SAFE_VALUE}、最低魔法 "
            f"{core.MP_SAFE_VALUE}、补魔魔法 {refill_mp}）：" + "；".join(brief), color="white")
        return needs

    def _hwnd_of(self, name):
        """按角色名取窗口句柄，不在本组返回 None。"""
        try:
            index = self.member_names.index(name)
        except ValueError:
            return None
        if index >= len(self.hwnds):
            return None
        return self.hwnds[index]

    def _member_still_low(self, name, kind, stage=None) -> bool:
        """喝/吃完一口后复查：这个人是不是还没到目标线（读不到就当已补上，不重复喂）。"""
        hwnd = self._hwnd_of(name)
        if hwnd is None:
            return False
        hp_pair, mp_pair = core.read_hp_mp_values(hwnd, stage)
        if kind == "potion":
            return bool(hp_pair and core.HP_SAFE_VALUE > 0 and hp_pair[0] < core.HP_SAFE_VALUE)
        refill_mp = core.mp_refill_value()
        return bool(mp_pair and refill_mp > 0 and mp_pair[0] < refill_mp)

    def _item_jobs(self, stage=None) -> list:
        """本次该做哪些「开谁的包、给谁用、用什么」：[(kind, 持有者, 窗口, [缺的人...]), ...]。

        只认持有者在本组的包；包里的东西谁来用都行，所以先算「谁真的缺」，再决定要不要开包。
        """
        needs = self._member_needs(stage)
        jobs = []
        plans = (("potion", core.AUTO_POTION, core.POTION_HOLDER, "血瓶"),
                 ("food", core.AUTO_FOOD, core.FOOD_HOLDER, "料理"))
        for kind, enabled, holder, kind_text in plans:
            if not enabled or not holder:
                continue
            targets = [name for name in needs[kind] if name in self.member_names]
            if not targets:
                continue
            hwnd = self._hwnd_of(holder)
            if hwnd is None:
                log(f"[{self.label}] 自动{kind_text}的持有角色「{holder}」不在本组，跳过", color="yellow")
                continue
            jobs.append((kind, holder, hwnd, targets))
        if jobs:
            log(f"[{self.label}] 这一轮要补：" + "；".join(
                f"{'料理' if kind == 'food' else '血瓶'}（{holder}包里）给 "
                f"{'、'.join(targets)}" for kind, holder, _hwnd, targets in jobs), color="white")
        return jobs

    def _held_now(self) -> bool:
        """本组此刻是不是正被丢卡挂起（丢卡会在这个组自己的窗口上开背包、点格子）。

        光在循环开头判一次 hold 不够：这一轮可能已经走到「排队等场景操作权」那一步，
        等锁期间丢卡把这组挂起、又让出鼠标，这一下就轮到它拿锁去点了——
        点下去就是点进战斗、把丢卡刚打开的背包顶掉（翻页后窗口自己进战斗就是这么来的）。
        所以拿到锁之后、真正动手之前必须再判一次，被挂起就这一步都不点。
        """
        return self.hold_for_discard.is_set()

    def _try_auto_items(self, stage=None) -> str:
        """血魔不足时从持有者的背包里给缺的人吃料理/喝血瓶，返回结果状态。

        完整流程（用户口径）：脱离战斗、结算画面消失后 → Ctrl+E 开持有者背包 →
        在 20 格里匹配料理/血瓶图标取第一个命中格 → 双击该格 → 成员列表点「缺的那个人」
        （本人第一行、其余按队伍顺序）→ 点「人」→ 生效；血瓶喝完复查生命，没到安全线再喝一口。

        :return: "ok"       补回来了
                 "unsafe"   包开了、也确实试过了，血魔还是不够（该暂停等人工）
                 "retry"    这次压根没补上（背包没打开 / 画面还没稳定 / 抢不到操作权），稍后再试
                 "idle"     战斗画面或没勾自动补给，本轮不动作
        """
        if not (core.AUTO_FOOD or core.AUTO_POTION):
            return ITEM_IDLE
        if stage not in (core.STAGE_SETTLEMENT, core.STAGE_WAITING):
            return ITEM_IDLE
        jobs = self._item_jobs(stage)
        if not jobs:
            # 有人不足但一件都补不了（没人低于物品阈值 / 持有者不在本组），只能交给暂停
            return ITEM_UNSAFE
        if self._held_now():
            # 本组正被丢卡占着窗口：这时候开包会把丢卡的背包顶掉，等丢完再说
            return ITEM_RETRY
        # 先等画面真的停稳（结算弹窗散干净）——只读画面、不占操作权，也不按键；
        # 结算弹窗没散就开包会被盖住、认不出格子，还会因为「以为没开」反复开关背包
        first_target = jobs[0][3][0]
        if not card_dropper.wait_bag_ready(self.leader_hwnd, self.label, first_target,
                                           self.stop_event):
            if self.stop_event.is_set():
                return ITEM_IDLE
            log(f"[{self.label}] 画面还没稳定到可以开背包，这次先不补，稍后再试", color="yellow")
            return ITEM_RETRY
        if not core.acquire_scene_lock(self.stop_event, self.label, "吃料理喝血瓶"):
            return ITEM_RETRY
        used_any = False
        bag_opened = False
        item_found = False
        try:
            if self._held_now():
                return ITEM_RETRY
            for kind, holder, hwnd, targets in jobs:
                if self.stop_event.is_set() or self._held_now():
                    return ITEM_RETRY
                # 复查时画面多半已经从结算回到等待了，按「当前实际画面」读，别拿旧阶段的 HUD 坐标；
                # 料理看「补魔魔法」、血瓶看生命安全值，都由 _member_still_low 按 kind 分派
                still_needs = lambda who, k=kind: self._member_still_low(who, k)
                report = {}
                used = card_dropper.use_items_from_bag(
                    hwnd, self.label, holder, kind, targets, self.member_names,
                    still_needs=still_needs, report=report)
                used_any = used_any or bool(used)
                bag_opened = bag_opened or bool(report.get("bag_open"))
                item_found = item_found or bool(report.get("item_found"))
                if not report.get("bag_open"):
                    break           # 包没开成，后面的 job 也别硬开（同一个画面问题）
        finally:
            core.release_scene_lock()
        # 补完之后画面可能已经换了一屏（结算 → 等待），复查也按当前实际阶段取 HUD 坐标
        now_stage = core.detect_stage(self.leader_hwnd, update_state=False)
        ok, _detail = self.check_safe(now_stage if now_stage in core.HP_MP_HUD_STAGES else None,
                                      quick=True)
        if ok:
            return ITEM_OK
        if not used_any and not item_found:
            # 一口都没吃上：包没打开 / 包里没认出料理 → 别急着暂停，稍后再试一次
            if not bag_opened:
                log(f"[{self.label}] 这次一口都没吃上（背包没打开），稍后再试", color="yellow")
            return ITEM_RETRY
        return ITEM_UNSAFE

    def _stack_shards_if_due(self) -> None:
        """自动叠碎片：哪个角色打满了指定场次，就在它这一场战斗开始时输入 /0 回车。

        触发时机固定为「刚进战斗」这一刻（用户要求：在下一次进入战斗中输入 /0），
        每个角色各自计场次；5 人一队时同组 5 个角色同时到点，就依次给 5 个窗口各叠一次。

        两条硬约束：
        1) 本组正在丢卡时绝对不叠：这时往同一个窗口敲 /0 回车会把丢卡的背包关掉，
           丢卡流程接着按背包坐标点，就变成点地面走位、遇敌进战斗，一格卡也丢不出去；
        2) 拿操作权只试一次（try_acquire），拿不到就这一场先不叠、下一场再试：
           排队式取锁会把本组主循环卡在战斗画面里几十秒，连结算和血量都盯不住。
        """
        if self.hold_for_discard.is_set():
            return
        every = core.STACK_EVERY
        if every <= 0:
            return
        due = [(name, hwnd) for name, hwnd in self.members()
               if hwnd is not None
               and self.battle_counts.get(name, 0) >= self.next_stack.get(name, every)]
        if not due:
            return
        for name, hwnd in due:
            if self.stop_event.is_set() or self.pause_event.is_set() or self.hold_for_discard.is_set():
                return
            if not core.try_acquire_scene_lock():
                log(f"[{self.label}] 场景操作权正被别的动作占用（多半在丢卡），"
                    f"这一场先不叠碎片，下一场再试", color="white")
                return
            try:
                if not card_dropper.stack_shards(hwnd, self.label, name):
                    return
            finally:
                core.release_scene_lock()
            # 叠成功才把门槛推到下一次；没成功留到下一场继续试
            self.next_stack[name] = self.battle_counts.get(name, 0) + every
            log(f"[{self.label}] {name} 已战斗 {self.battle_counts.get(name, 0)} 场，"
                f"叠完这次碎片后，下一次要等打满到 {self.next_stack[name]} 场", color="white")

    def _wait_battle_finish(self) -> None:
        """战斗画面里等结算画面出现：画面每 POLL_INTERVAL 判一次，血魔每 BATTLE_SAFE_POLL 查一次。

        画面轮询保持 1 秒（和原来一样，不提高截图频率；战斗->结算实测约 1 秒，1 秒粒度正好）；
        血魔只读 HUD 那一小块，按更长的间隔查，低血仍能在一两秒内发现并暂停本组。
        收到停止/暂停信号或血魔不足都立即返回，交给主循环处理。
        """
        deadline = time.time() + core.BATTLE_WAIT_TIMEOUT
        target = (core.STAGE_SETTLEMENT, core.STAGE_WAITING)
        next_safe = time.time()
        while not self.stop_event.is_set() and not self.pause_event.is_set():
            if time.time() >= deadline:
                log(f"[{self.label}] 等结算画面超过 {int(core.BATTLE_WAIT_TIMEOUT)} 秒，重新判定画面",
                    color="yellow")
                return
            # 自己轮询而不用 wait_for_stage：那个函数每次进去都要先截一张，反复调用会重复截同一帧
            if not core.wait_seconds(core.POLL_INTERVAL, self.stop_event, self.pause_event):
                return
            stage = core.detect_stage(self.leader_hwnd)
            if stage in target:
                return
            if time.time() >= next_safe:
                # 战斗里血魔不足不直接暂停（开不了背包，暂停就永远补不上）：
                # 只有真的暂停/停止信号才退出等待，否则继续盯到结算画面出现
                self._guard_safe(core.STAGE_BATTLE, quick=True)
                if self.stop_event.is_set() or self.pause_event.is_set():
                    return
                next_safe = time.time() + core.BATTLE_SAFE_POLL

    # ---------- 场景动作（全部串行化） ----------

    def _on_move(self, dx, dy) -> None:
        """走位监听：每次走位点击（或遇敌走一步）后按「走了几格」推算当前坐标。"""
        if self.est_coord is None:
            return
        self.est_coord = (self.est_coord[0] + int(dx), self.est_coord[1] + int(dy))

    def _need_locate(self) -> bool:
        """现在要不要重新读真实坐标：还没有基准，或距上次定位已经进入 LOCATE_EVERY 场战斗。

        计数器 battles_since_locate 每进一场战斗 +1、每次定位成功清零，
        所以在路线端点定位过之后，接下来的场次从 0 重新数，不会因为「到点」再额外插一次定位。
        """
        if self.est_coord is None:
            return True
        return core.should_locate(self.battles_since_locate)

    def _locate(self, reason="") -> tuple:
        """读一次真实坐标，作为新的推算基准（读不到返回 None）。

        两次定位之间不做跳变判断，所以这里读到坐标后要顺手做一次随机传送检查。
        读到了就把「距上次定位几场」清零；正好站在路线点上时记下这个点已经定位过。
        """
        loc = core.get_location(self.leader_hwnd)
        if loc is None:
            log(f"[{self.label}] 重新定位失败（读不到坐标），下一轮再读", color="yellow")
            return None

        east, south = loc
        estimate = self.est_coord
        self.est_coord = (east, south)
        self.battles_since_locate = 0
        if core.WALK_MODE == core.MODE_CENTER:
            # 坐标基准换了，原来那条路径的起点已经不对：作废，下一轮按新坐标重新生成
            self._reset_center_path()
        if core.WALK_MODE == core.MODE_ROUTE and self._reached_route_node():
            # 这个路线点刚刚定位过：站在点上再打几场，不要每场都回等待画面读一次
            self._node_located_index = self.route_index
        prefix = f"重新定位（{reason}）" if reason else "重新定位"
        if estimate is None:
            log(f"[{self.label}] {prefix}：当前坐标 东 {east} 南 {south}", color="green")
        elif tuple(estimate) != (east, south):
            log(f"[{self.label}] {prefix}：实际坐标 东 {east} 南 {south}，推算 东 {estimate[0]} "
                f"南 {estimate[1]}，偏差 {core.coord_distance(estimate, (east, south))} 格，"
                f"以实际坐标为准", color="yellow")
        else:
            log(f"[{self.label}] {prefix}：当前坐标 东 {east} 南 {south}（推算一致）", color="green")
        return loc

    # ---------- 中心点模式：移动全在结算画面做，坐标只按推算 ----------

    def _reset_center_path(self) -> None:
        """作废当前走动路径：定位后坐标变了、或路径走完，都要重新生成。"""
        self.center_path = []
        self.center_path_index = 0

    def _build_center_path(self, start) -> list:
        """从 start 的下一格开始，预生成一条 CENTER_PATH_STEPS 步的四方向路径。

        规则：每个路径点都必须落在「中心点 ± 行走范围」的方框内，且相邻两点只差一格，
        也就是正好能用结算画面四周的四个方向点一步一步点过去。

        start 已经超出走动范围（被传送 / 之前走偏）时返回空列表，交给走回中心点的
        逻辑先把人物带回范围里，回来之后再重新生成。
        """
        if start is None:
            return []
        east, south = start
        if core.is_out_of_center(east, south):
            return []
        path = []
        cur = (east, south)
        for _ in range(core.CENTER_PATH_STEPS):
            options = []
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nxt = (cur[0] + dx, cur[1] + dy)
                if not core.is_out_of_center(nxt[0], nxt[1]):
                    options.append(nxt)
            if not options:      # 行走范围是 0（不许走）：路径到此为止
                break
            cur = random.choice(options)
            path.append(cur)
        if path:
            log(f"[{self.label}] 生成 {len(path)} 步走动路径（中心点 东 {core.CENTER_POSITION[0]}"
                f" 南 {core.CENTER_POSITION[1]}，范围 ±{core.RANDOM_MOVE_SIZE}，"
                f"从 东 {east} 南 {south} 起步）", color="white")
        return path

    def _center_path_direction(self) -> tuple:
        """按预生成的路径取下一格的方向；路径没生成 / 走完了 / 推算坐标对不上就重建。"""
        if self.est_coord is None:
            return 0, 0
        east, south = self.est_coord
        if not self.center_path or self.center_path_index >= len(self.center_path):
            self.center_path = self._build_center_path(self.est_coord)
            self.center_path_index = 0
        if not self.center_path:
            return 0, 0
        nxt = self.center_path[self.center_path_index]
        if abs(nxt[0] - east) + abs(nxt[1] - south) != 1:
            # 推算坐标和路径对不上（被传送 / 点歪了）：以推算坐标为准重排一条新路
            log(f"[{self.label}] 推算坐标 东 {east} 南 {south} 与路径点 东 {nxt[0]} 南 {nxt[1]}"
                f" 对不上，重新生成走动路径", color="yellow")
            self.center_path = self._build_center_path(self.est_coord)
            self.center_path_index = 0
            if not self.center_path:
                return 0, 0
            nxt = self.center_path[0]
        return nxt[0] - east, nxt[1] - south

    def _center_direction(self) -> tuple:
        """中心点模式这一格往哪走：回中心时朝中心点，平时按预生成的路径走下一格。

        结算画面只能点画面四周的四个方向点（东/南/西/北），路径本身就是四方向、每步
        一格，所以取出来就是一个纯粹的单轴方向，不会再出现「往中间点」的动作。
        """
        if self.est_coord is None:
            return 0, 0
        if self.center_returning:
            cx, cy = core.CENTER_POSITION
            east, south = self.est_coord
            dx = (cx > east) - (cx < east)
            dy = (cy > south) - (cy < south)
            if dx and dy:
                if abs(cx - east) >= abs(cy - south):
                    dy = 0
                else:
                    dx = 0
            return dx, dy
        return self._center_path_direction()

    def _center_at_center(self, tolerance=None) -> bool:
        """推算坐标是否已经回到中心点（两个方向的偏差都在容差内）。"""
        if self.est_coord is None:
            return False
        cx, cy = core.CENTER_POSITION
        tol = core.ROUTE_REACH_TOLERANCE if tolerance is None else int(tolerance)
        return (abs(self.est_coord[0] - cx) <= tol
                and abs(self.est_coord[1] - cy) <= tol)

    def _center_step(self, stage) -> str:
        """中心点模式走一格：结算/等待画面都直接点四周方向点，坐标只按推算记账。

        结算画面是半透明弹窗，四周的四个方向点始终露在外面，所以不用等它消失、也不用
        等回到等待画面：点一下就走一格接下一场。点完只做一次快速判定——画面变成战斗
        才算这一格真的走了；还在结算/等待说明这一下没进战斗（关掉步步遇敌、落点被挡），
        交给下一轮接着走，并把「连续没进战斗」的次数加一。

        :param stage: 点击时所在的画面（只用于日志与场景锁的紧急程度）
        :return: battle 进了战斗 / waiting 回到等待画面 / settlement 仍在结算 / none 没点
        """
        dx, dy = self._center_direction()
        if not (dx or dy):
            return "none"
        if not core.acquire_scene_lock(self.stop_event, self.label, "中心点走位",
                                       urgent=(stage == core.STAGE_SETTLEMENT)):
            return "none"
        clicked = False
        try:
            if self._held_now():
                return "none"
            clicked = core.click_battle_end_heading(
                self.leader_hwnd, dx, dy, self.label, by_message=False, jitter=0)
            if clicked:
                where = "结算" if stage == core.STAGE_SETTLEMENT else "等待"
                log(f"[{self.label}] {where}画面往{core.heading_name(dx, dy)}走一格"
                    f"（点 {core.BATTLE_END_HEADING.get((dx, dy))}）", color="green")
        finally:
            core.release_scene_lock()
        if not clicked:
            # 落点不在游戏窗口上（被别的程序盖住），这一轮不算走过，下一轮再看
            return "none"

        new_stage = core.wait_for_stage(
            self.leader_hwnd,
            (core.STAGE_BATTLE, core.STAGE_WAITING, core.STAGE_SETTLEMENT),
            self.stop_event, core.SETTLE_MOVE_WAIT_TIMEOUT, self.pause_event,
            grace=core.SWITCH_GRACE, first_interval=core.SWITCH_FAST_POLL)
        if new_stage in (core.STAGE_BATTLE, core.STAGE_WAITING):
            # 画面已经离开结算：这一格确实走了，推算坐标跟着走一格
            self._on_move(dx, dy)
            if not self.center_returning and self.center_path_index < len(self.center_path):
                # 路径是按格推进的：走成功一格就前进一格，走完整条路径才会重新定位
                self.center_path_index += 1
        if new_stage == core.STAGE_BATTLE:
            self.center_miss = 0
            return "battle"
        self.center_miss += 1
        return "waiting" if new_stage == core.STAGE_WAITING else "settlement"

    def _center_need_locate(self) -> bool:
        """中心点模式现在要不要回等待画面读一次真实坐标。

        四种情况读：还没有坐标基准；预生成的走动路径已经走完；距离上次定位已经打了
        LOCATE_EVERY 场；连续 CENTER_MISS_LIMIT 次走位都没进战斗（位置多半已经不对了）。
        正在回中心点时，推算到位就回去核对一次。
        """
        if self.est_coord is None:
            return True
        if self.center_returning:
            return self._center_at_center()
        if self.center_path and self.center_path_index >= len(self.center_path):
            return True
        if self._need_locate():
            return True
        return self.center_miss >= core.CENTER_MISS_LIMIT

    def _center_locate_cycle(self) -> None:
        """中心点模式的重新定位：回等待画面读真实坐标，超出行走范围就走回中心点。

        回走全程在结算画面点方向点、坐标按推算走；推算回到中心点后强制定位核对一次，
        真实坐标与中心点的偏差在「端点容差」之内才算真的回到了中心，之后照常挂机。
        """
        returning = self.center_returning
        if returning:
            reason = "回到中心点核对"
        elif self.center_path and self.center_path_index >= len(self.center_path):
            reason = f"{len(self.center_path)} 步走动路径走完"
        elif self.center_miss >= core.CENTER_MISS_LIMIT:
            reason = f"连续 {self.center_miss} 次走位没进战斗"
        elif self.est_coord is None:
            reason = "还没有坐标基准"
        else:
            reason = f"距上次定位已 {self.battles_since_locate} 场"

        estimate = self.est_coord
        loc = self._locate_here(reason)
        if loc is None:
            # 读不到坐标（结算没散/坐标 HUD 没出来）：保持原状，下一轮再试
            time.sleep(core.POLL_INTERVAL)
            return

        if self._handle_teleport(loc[0], loc[1], reference=estimate):
            return
        if self._walk_home():
            return
        if core.WALK_BACK_PLAN == "坎村" and core.is_teleported(loc[0], loc[1]):
            log(f"[{self.label}] 坐标疑似被系统传送，开始走回坎村门口", color="yellow")
            self._teleport_recover()
            return

        self.center_miss = 0
        tolerance = core.ROUTE_REACH_TOLERANCE
        near = (abs(loc[0] - core.CENTER_POSITION[0]) <= tolerance
                and abs(loc[1] - core.CENTER_POSITION[1]) <= tolerance)
        if near:
            if returning:
                log(f"[{self.label}] 已回到中心点（实际坐标 东 {loc[0]} 南 {loc[1]}，"
                    f"与中心点偏差在 {tolerance} 格内），继续挂机", color="green")
            self.center_returning = False
            return
        if core.is_out_of_center(loc[0], loc[1]) or returning:
            cx, cy = core.CENTER_POSITION
            if returning:
                log(f"[{self.label}] 核对：实际坐标 东 {loc[0]} 南 {loc[1]}，离中心点还差"
                    f" 东 {abs(loc[0] - cx)} 南 {abs(loc[1] - cy)} 格（容差 {tolerance} 格），"
                    f"继续走回中心点", color="yellow")
            else:
                log(f"[{self.label}] 偏离中心点范围（实际坐标 东 {loc[0]} 南 {loc[1]}，"
                    f"中心点 东 {cx} 南 {cy}，范围 ±{core.RANDOM_MOVE_SIZE}），"
                    f"开始走回中心点", color="green")
            self.center_returning = True
            return
        # 在范围里、也不是回中心核对：正常继续随机走
        self.center_returning = False

    def _center_loop_step(self, stage) -> None:
        """中心点模式一步：该定位就定位，走偏/连续没进战斗就走回中心，否则随便走一格。"""
        if self._center_need_locate():
            self._center_locate_cycle()
            return
        if self.est_coord is None:
            time.sleep(core.POLL_INTERVAL)
            return
        if self._walk_home():
            return
        if self.center_returning or core.is_out_of_center(self.est_coord[0], self.est_coord[1]):
            self.center_returning = True
            self._center_step(stage)
            return
        self._center_step(stage)

    def _teleport_recover(self) -> None:
        """被系统传送后的回村恢复：全局串行，同一时刻只允许一组操作鼠标。

        本组取得场景操作权后一路走回坎村门口；回到门口若仍在等待画面，立即点一次遇敌并等
        进入战斗/结算，确认本组已经进战（不再需要用鼠标）后才放开操作权，让另一组被传送的
        队伍接着移动，避免两组同时走位互相抢鼠标把路线点乱。
        """
        if not core.acquire_scene_lock(self.stop_event, self.label, "回村走位"):
            return
        try:
            if self._held_now():
                return
            core.walk_back_to_village(self.leader_hwnd, self.label, self.stop_event, self.pause_event)
            if self.stop_event.is_set() or self.pause_event.is_set():
                return
            # 已走到门口但仍在等待画面：先点一次遇敌，等真的进战（或出结算）再放开鼠标
            if core.detect_stage(self.leader_hwnd) == core.STAGE_WAITING:
                core.activate_window(self.leader_hwnd)
                core.click_random_encounter(self.leader_hwnd, self.label)
                core.wait_for_stage(self.leader_hwnd, (core.STAGE_BATTLE, core.STAGE_SETTLEMENT),
                                    self.stop_event, core.ENCOUNTER_WAIT_TIMEOUT, self.pause_event,
                                    grace=core.SWITCH_GRACE, first_interval=core.SWITCH_FAST_POLL)
        finally:
            core.release_scene_lock()
            # 门口那次遇敌是随机点，走了几格不知道，坐标基准作废，等下一次重新定位
            self.est_coord = None

    def _pick_walk_direction(self) -> tuple:
        """中心点模式挑一个遇敌走位方向：偏出范围就往回收，否则随机走一格。

        每步都按「走一格」判断，走完仍在 RANDOM_MOVE_SIZE 范围里，避免越走越远。
        """
        if self.est_coord is None:
            return 0, 0
        cx, cy = core.CENTER_POSITION
        east, south = self.est_coord
        candidates = []
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            next_east, next_south = east + dx, south + dy
            if not core.is_out_of_center(next_east, next_south):
                candidates.append((dx, dy))
        if not candidates:
            # 已经在范围边上且四边都会出界：直接朝中心点走
            return (cx > east) - (cx < east), (cy > south) - (cy < south)
        return random.choice(candidates)

    def _pick_move_direction(self) -> tuple:
        """结算画面里这一格往哪走：路线模式朝当前路线点，中心点模式按范围随机挑一格。

        :return: (东向格数, 南向格数)，只能是 (1,0)/(-1,0)/(0,1)/(0,-1)，没有方向返回 (0,0)
        """
        if core.WALK_MODE == core.MODE_ROUTE and core.ROUTE_POINTS and self.est_coord is not None:
            target = core.ROUTE_POINTS[self.route_index % len(core.ROUTE_POINTS)]
            dx = target[0] - self.est_coord[0]
            dy = target[1] - self.est_coord[1]
            if abs(dx) >= abs(dy) and dx:
                return (1 if dx > 0 else -1), 0
            if dy:
                return 0, (1 if dy > 0 else -1)
            return 0, 0
        dx, dy = self._pick_walk_direction()
        # 结算画面四周只有东/南/西/北四个点，斜着走没有能点的位置，只取偏得多的那一个方向
        if dx and dy:
            if abs(dx) >= abs(dy):
                dy = 0
            else:
                dx = 0
        return dx, dy

    def _encounter(self) -> None:
        """常规遇敌：朝一个方向点「画面四周的方向点」，触发随机遇敌后等进战/出结算。

        只点 coordinates.BATTLE_END_HEADING 那四个角之一（东/南/西/北），绝不点画面中间：
        结算弹窗就在正中间，万一这一下下手时它还没散掉，点中间等于把结算点掉，容易被
        判定异常掉线。四个角一直在弹窗外面。
        游戏里开着「步步遇敌」：点一下角色只走一格就进战斗，所以一次点击就够了，
        不需要把一次移动拆成好几下点击；推算坐标按「走了一格」记账。
        """
        if not core.acquire_scene_lock(self.stop_event, self.label, "点击遇敌", urgent=True):
            return
        clicked = False
        try:
            if self._held_now():
                return
            core.activate_window(self.leader_hwnd)
            dx, dy = self._pick_walk_direction()
            if dx or dy:
                clicked = core.click_encounter_step(self.leader_hwnd, dx, dy, self.label)
        finally:
            core.release_scene_lock()
        if not clicked:
            # 落点不在游戏窗口上（被别的程序盖住），本轮不等待，下一轮重新判定
            time.sleep(core.POLL_INTERVAL)
            return
        core.wait_for_stage(self.leader_hwnd, (core.STAGE_BATTLE, core.STAGE_SETTLEMENT),
                            self.stop_event, core.ENCOUNTER_WAIT_TIMEOUT, self.pause_event,
                            grace=core.SWITCH_GRACE, first_interval=core.SWITCH_FAST_POLL)

    def _handle_teleport(self, east, south, reference=None) -> bool:
        """随机传送检测：坐标跳变过大时按设置自动走回原位置，或暂停本组等人工处理。

        :param reference: 判断跳变的参照点（两次定位之间用推算坐标更准）；默认用上次真实坐标
        :return: True 表示已经处理（调用方本轮直接 continue，不再走位/遇敌）
        """
        base = tuple(reference) if reference is not None else self.last_coord
        self.last_coord = (east, south)
        if not core.is_teleport_jump(base, (east, south)):
            return False

        log(f"[{self.label}] 坐标从 东 {base[0]} 南 {base[1]} 跳到 东 {east} 南 {south}"
            f"（{core.coord_distance(base, (east, south))} 格），判定为被系统随机传送", color="yellow")
        if core.TELEPORT_HANDLE == core.TELEPORT_MANUAL:
            self.pause_reason = (f"被随机传送（东 {east} 南 {south}），"
                                f"请手动走回 东 {base[0]} 南 {base[1]} 后点继续")
            log(f"[{self.label}] {self.pause_reason}", color="red")
            self.pause_event.set()
            return True

        # 记下要走回的原位置：回程中途遇敌会中断，但目标保留，下一轮接着走
        self.walk_home_target = tuple(base)
        # 位置已经变了，之前生成的那条抖动路线作废，回到起点后重新生成
        self.shake_legs = None
        self.shake_leg_index = 0
        log(f"[{self.label}] 开始按「{core.WALK_BACK_PLAN}」方案走回原位置 东 {base[0]} 南 {base[1]}",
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
            if self._held_now():
                return True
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
            # 回程里每一步都读了真实坐标，读到的位置直接当新的推算基准
            if self.last_coord is None:
                self.est_coord = None
            else:
                self.est_coord = tuple(self.last_coord)
                self.battles_since_locate = 0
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

    def _reached_route_node(self) -> bool:
        """路线模式下推算坐标是不是已经到了当前路线点（在容差内）。"""
        if core.WALK_MODE != core.MODE_ROUTE or not core.ROUTE_POINTS:
            return False
        if self.est_coord is None:
            return False
        target = core.ROUTE_POINTS[self.route_index % len(core.ROUTE_POINTS)]
        tolerance = core.ROUTE_REACH_TOLERANCE
        return (abs(target[0] - self.est_coord[0]) <= tolerance
                and abs(target[1] - self.est_coord[1]) <= tolerance)

    def _should_locate_now(self) -> bool:
        """这一场结算要不要停下来读真实坐标。

        两条独立的触发条件：
        1) 距上次定位已经进入 LOCATE_EVERY 场战斗（计数到点）；
        2) 推算坐标到了当前路线点，且这个点这一趟还没定位过。
        两种情况定位后都会把计数器清零，所以端点定位之后从 0 重新数，
        不会出现「刚打完 10 场定位一次、站到端点再定位一次」这种连着两次的浪费。
        """
        if self._reached_route_node() and self._node_located_index != self.route_index:
            return True
        return self._need_locate()

    def _locate_here(self, reason) -> tuple | None:
        """回到等待画面读一次真实坐标：按设置等结算自己消失，或点一次窗口中央跳过。

        :return: 读到的真实坐标 (东, 南)；读不到返回 None（画面没回到等待、坐标 HUD 没出来等）
        """
        first_time = self._settle_clicked_count != self.battle_count
        if first_time:
            # 这一场结算已经动过手，之后只等画面变化，绝不连点
            self._settle_clicked_count = self.battle_count
        click_mode = core.LOCATE_MODE == core.LOCATE_MODE_CLICK
        if click_mode and first_time:
            if not core.acquire_scene_lock(self.stop_event, self.label, "点击结算", urgent=True):
                return None
            try:
                if self._held_now():
                    return None
                log(f"[{self.label}] 该重新定位了（{reason}），点一次窗口中央跳过结算后读坐标",
                    color="green")
                core.click_center(self.leader_hwnd, self.label, "结算点击")
            finally:
                core.release_scene_lock()
            timeout = core.SETTLEMENT_WAIT_TIMEOUT
        else:
            if first_time:
                log(f"[{self.label}] 该重新定位了（{reason}），等这场结算自己消失后读坐标",
                    color="green")
            timeout = core.SETTLEMENT_AUTO_TIMEOUT

        stage = core.wait_for_stage(self.leader_hwnd, (core.STAGE_WAITING,), self.stop_event,
                                    timeout, self.pause_event,
                                    grace=core.SWITCH_GRACE if click_mode and first_time else None,
                                    first_interval=core.SWITCH_FAST_POLL)
        if stage == core.STAGE_WAITING:
            return self._locate(reason)
        log(f"[{self.label}] 结算画面还没消失（{stage}），这一轮不定位，下一轮再试", color="white")
        return None

    def _settlement_move_on(self) -> None:
        """平时：结算画面是半透明的，点它四周的方向点让角色走一格，接下一场战斗。

        一律用真实光标点击：实测这个客户端对投递给它的鼠标消息不作反应（点完照样
        停在结算画面等它自己消失），只有真实光标点击才会立刻走一格进战斗。
        点完先看画面有没有变成战斗：变成了才算这一格真的走了（推算坐标加一格）；
        还停在结算画面就马上再点，一场最多试 core.SETTLE_HEADING_ATTEMPTS 次，
        超过就等结算自己消失。
        """
        if self._settle_clicked_count != self.battle_count:
            # 换到新的一场结算：重新计次数
            self._settle_clicked_count = self.battle_count
            self._settle_attempts = 0

        if self._settle_attempts >= core.SETTLE_HEADING_ATTEMPTS:
            # 点了几次画面都没变：不再折腾鼠标，等这场结算自己消失
            if self._settle_attempts == core.SETTLE_HEADING_ATTEMPTS:
                self._settle_attempts += 1
                log(f"[{self.label}] 点了 {core.SETTLE_HEADING_ATTEMPTS} 次方向点结算还在，"
                    f"这一场等它自己消失", color="white")
            time.sleep(core.POLL_INTERVAL)
            return

        dx, dy = self._pick_move_direction()
        if not (dx or dy):
            # 推算坐标还没有（刚启动 / 刚被传送），没有方向可走，等结算自己消失进等待画面
            time.sleep(core.POLL_INTERVAL)
            return

        if not core.acquire_scene_lock(self.stop_event, self.label, "结算走位", urgent=True):
            return
        clicked = False
        try:
            if self._held_now():
                return
            clicked = core.click_battle_end_heading(
                self.leader_hwnd, dx, dy, self.label, by_message=False,
                jitter=core.SETTLE_HEADING_JITTER if self._settle_attempts else 0)
            if clicked:
                log(f"[{self.label}] 结算画面往{core.heading_name(dx, dy)}走一格"
                    f"（点 {core.BATTLE_END_HEADING.get((dx, dy))}）", color="green")
        finally:
            core.release_scene_lock()
        if not clicked:
            # 落点不在游戏窗口上（被别的程序盖住），下一轮再看，不算试过一次
            time.sleep(core.POLL_INTERVAL)
            return

        self._settle_attempts += 1
        # 结算关掉（进战斗或回到等待画面）就算这一格走出去了。
        # 实测点对了 0.5 秒内就切到战斗：先静等 SWITCH_GRACE 再截第一张（省掉「点完立刻截、
        # 必然还是结算画面」那一张），过渡期再快查一次，之后回到 1 秒节奏。
        stage = core.wait_for_stage(self.leader_hwnd,
                                    (core.STAGE_BATTLE, core.STAGE_WAITING),
                                    self.stop_event, core.SETTLE_MOVE_WAIT_TIMEOUT,
                                    self.pause_event,
                                    grace=core.SWITCH_GRACE,
                                    first_interval=core.SWITCH_FAST_POLL)
        if stage in (core.STAGE_BATTLE, core.STAGE_WAITING):
            # 结算画面没了：这一格确实走了，推算坐标跟着走一格
            self._on_move(dx, dy)
            return
        log(f"[{self.label}] 点了方向点还是结算画面（第 {self._settle_attempts} 次没点动），"
            f"再点一次", color="yellow")

    def _settlement_done(self) -> None:
        """结算画面处理。

        坐标只能在等待画面读到，所以分两种场次：
        - 该定位的那一场（距上次定位又进入 N 场战斗，或推算坐标第一次走到当前路线点）：
          按设置回到等待画面（等结算自己消失 / 点一次窗口中央跳过），读一次真实坐标；
        - 其余场次：结算画面是半透明弹窗，点它四周的方向点直接走一格接下一场战斗，
          全程不进等待画面、也不读坐标，位置按推算记账。

        中心点模式整段交给 _center_loop_step：走位同样在结算画面点方向点完成，
        该定位/该回中心点时它自己会回等待画面读一次坐标。
        """
        if core.WALK_MODE == core.MODE_CENTER:
            self._center_loop_step(core.STAGE_SETTLEMENT)
            return
        if self._should_locate_now():
            if self._reached_route_node() and self._node_located_index != self.route_index:
                reason = f"走到路线点 东 {self.est_coord[0]} 南 {self.est_coord[1]}"
            elif self.est_coord is None:
                reason = "还没有坐标基准"
            else:
                reason = f"距上次定位已 {self.battles_since_locate} 场"
            self._locate_here(reason)
            return
        self._settlement_move_on()

    def _route_step(self) -> None:
        """路线模式走一步：朝当前路线点走，到了就切下一个点（每组各自记下标）。"""
        if not core.ROUTE_POINTS:
            log(f"[{self.label}] 路线模式没有配置坐标点，本组停止", color="red")
            self.stop_event.set()
            return

        target = core.ROUTE_POINTS[self.route_index % len(core.ROUTE_POINTS)]
        if self.est_coord is None:
            # 还没有推算基准（刚启动/刚被传送）：先定位一次，之后才走得动
            if self._locate("路线起点") is None:
                time.sleep(core.POLL_INTERVAL)
                return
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
            if self._held_now():
                return
            result = self._walk_route_leg(target)
        finally:
            core.release_scene_lock()

        if result in ("arrived", "limits"):
            if result == "limits":
                log(f"[{self.label}] 没能走到 东 {target[0]} 南 {target[1]}，先切下一个路线点", color="yellow")
            self.route_index = (self.route_index + 1) % len(core.ROUTE_POINTS)
            self._node_located_index = None    # 换了一个路线点：新点这一趟还要再定位一次
            if self.route_index == 0:
                # 绕回起点：这一轮走完了，下一轮重新生成抖动路线
                self.shake_legs = None
                self.shake_leg_index = 0
                log(f"[{self.label}] 已回到起点，下一轮重新生成抖动路线", color="white")
            # 走到用户定义的路线节点：不管打了几场，都强制重新定位一次，把累积误差清零
            self._locate("到达路线点")
            next_target = core.ROUTE_POINTS[self.route_index]
            log(f"[{self.label}] 下一个路线点（{self.route_index + 1}/{len(core.ROUTE_POINTS)}）："
                f"东 {next_target[0]} 南 {next_target[1]}", color="green")

    @staticmethod
    def _near(point, other, tolerance=None) -> bool:
        """两个坐标是不是在容差内（路线点判定用）。"""
        tol = core.ROUTE_REACH_TOLERANCE if tolerance is None else tolerance
        return abs(point[0] - other[0]) <= tol and abs(point[1] - other[1]) <= tol

    def _walk_route_leg(self, target) -> str:
        """走向当前路线点：抖动开启就按「这一轮开局生成好的抖动路线」走过去。

        一轮路线（A→B→C→…→A）只在离开起点那一刻生成一次，之后严格照这些点走；
        中途遇敌被打断会记住走到第几个点，下次接着走同一条路线；
        走完一整轮（回到起点）后才重新生成一条新的抖动路线。

        shake_legs[i] 是「从路线点 i 走到路线点 i+1」那一段，而 route_index 指的是
        「正走向哪个路线点」，所以这两者差一段：走向 route_index 要走的是 i = route_index-1
        那一段。搞错这一段位会让走位方向跟结算画面走位的方向相反（往东走一格、
        下一场又往西点一格），人就在原地来回晃。

        坐标只在等待画面读得到：读不到时用推算坐标（上次定位 + 已走格数）起步，
        不当成错误——刚点击跳过结算画面那一刻读不到坐标是正常的。
        """
        progress = {}
        if not core.ROUTE_SHAKE_ENABLED:
            result = core.walk_to_point(self.leader_hwnd, target, self.label,
                                        self.stop_event, self.pause_event,
                                        start_loc=self.est_coord, progress=progress)
            self._sync_walk_loc(progress)
            return result

        if not self.shake_legs:
            self.shake_legs = core.build_shake_round(core.ROUTE_POINTS, core.ROUTE_SHAKE_RANGE)
            self.shake_leg_index = 0
            total = sum(len(leg) for leg in self.shake_legs)
            log(f"[{self.label}] 开始新一轮抖动路线（抖 {core.ROUTE_SHAKE_RANGE} 格）："
                f"从起点出发绕 {len(core.ROUTE_POINTS)} 个路线点，共 {total} 个点，"
                f"走完回到起点再重新生成", color="white")
        index = (self.route_index - 1) % len(self.shake_legs)
        path = self.shake_legs[index]
        if not path:
            return "arrived"
        # 已经站在这一段的终点上（刚开始挂机、或上一场结算走位正好把它走完了）：
        # 这一段就没必要再走，直接算到达，免得从终点又往回走整段。
        # 这里要严格相等：差一格就得走完那一格，否则会提前掉头
        if self.est_coord is not None and self._near(self.est_coord, path[-1], 0):
            return "arrived"
        result = core.walk_shake_path(self.leader_hwnd, path, self.label,
                                      self.stop_event, self.pause_event, progress,
                                      start_index=self.shake_leg_index,
                                      start_loc=self.est_coord)
        self._sync_walk_loc(progress)
        if result == "arrived":
            self.shake_leg_index = 0
        else:
            self.shake_leg_index = int(progress.get("index") or self.shake_leg_index)
            if result == "failed":
                # 连推算坐标都没有（还没定位过）：这次不走，下一轮定位后再走
                self.shake_leg_index = 0
        return result

    def _sync_walk_loc(self, progress) -> None:
        """把走位函数回传的坐标同步成新的推算基准（走位中读到真实坐标时会比推算更准）。"""
        loc = progress.get("loc") if progress else None
        if loc is None:
            return
        self.est_coord = tuple(loc)
        self.last_coord = tuple(loc)

    # ---------- 主循环 ----------

    def _loop(self) -> None:
        """本组后台挂机主循环：按画面阶段调度 等待 -> 战斗 -> 结算 -> 等待。"""
        last_stage = None
        # 走位监听按线程注册：本组每次点击走了几格都记到自己的推算坐标上
        core.set_move_listener(self._on_move)
        try:
            while not self.stop_event.is_set():
                # 暂停：原地等待（含血魔不足的自动暂停），恢复或收到停止信号后再继续
                if self.pause_event.is_set():
                    if not core.wait_while_paused(self.pause_event, self.stop_event, self.label):
                        break
                    last_stage = None      # 恢复后重新判定，避免把暂停前的阶段当成相邻阶段
                    self._settle_checked = False   # 恢复后若还在结算画面，要重新查一次血魔
                    continue

                stage = core.detect_stage(self.leader_hwnd, update_state=False)
                self.stage = stage
                if stage == core.STAGE_BATTLE:
                    # 每进入一场战斗 +1（同一场里画面抖动到「未识别」不算新的一场）
                    if not self._in_battle:
                        self._in_battle = True
                        self.battles_since_locate += 1
                        if core.LOCATE_EVERY > 0:
                            pace = f"每 {core.LOCATE_EVERY} 场重新定位一次"
                        elif core.WALK_MODE == core.MODE_CENTER:
                            pace = (f"不按次数定位，连续 {core.CENTER_MISS_LIMIT} 次没进战斗"
                                    f"才强制定位回中心")
                        else:
                            pace = "不按次数定位，到路线端点才定位"
                        log(f"[{self.label}] 进入战斗（距上次定位第 {self.battles_since_locate} 场，"
                            f"{pace}）", color="green")
                        # 自动叠碎片：打满指定场次的角色，在这一场战斗开始时输入 /0
                        self._stack_shards_if_due()
                else:
                    self._in_battle = False
                    # 一场战斗在「战斗画面 -> 结算画面」这一刻才算打完、记一次总数
                    if stage == core.STAGE_SETTLEMENT and last_stage == core.STAGE_BATTLE:
                        self.battle_count += 1
                        for name in self.member_names:
                            self.battle_counts[name] = self.battle_counts.get(name, 0) + 1
                        log(f"[{self.label}] 战斗结束进入结算（本组已战斗 {self.battle_count} 次）",
                            color="green")
                last_stage = stage

                # 本组正被丢卡（且不是正在战斗的那一队）：不点鼠标、不点结算、不走位，
                # 让画面自己回到等待画面，交给丢卡流程开背包
                if self.hold_for_discard.is_set():
                    time.sleep(0.3)
                    continue

                if stage != core.STAGE_SETTLEMENT:
                    self._settle_checked = False     # 下一次结算画面要重新查一次血魔

                # 血魔低于安全值立刻暂停本组（不影响其它组）。
                # 战斗画面由 _wait_battle_finish 边等结算边查；结算画面在下面点之前查。
                if stage not in (core.STAGE_BATTLE, core.STAGE_SETTLEMENT) and not self._guard_safe(stage):
                    continue

                if stage == core.STAGE_WAITING:
                    if core.WALK_MODE == core.MODE_ROUTE:
                        self._route_step()
                        continue

                    # 中心点模式：走位在结算画面就做掉了；这里是「结算点完没进战斗」
                    # 或者定位/回中心点回到等待画面时的补步，走位口径与结算画面完全一致
                    self._center_loop_step(core.STAGE_WAITING)
                    continue

                elif stage == core.STAGE_BATTLE:
                    # 战斗画面不做操作，只等结算画面出现；但血魔要持续盯着，
                    # 一旦掉到安全值以下就立刻中断等待、暂停本组（不能等这场打完）
                    log(f"[{self.label}] 战斗中，等待结算画面", color="white")
                    self._wait_battle_finish()

                elif stage == core.STAGE_SETTLEMENT:
                    # 结算画面是“点一下就接着打下一场”的岔路口：点之前必须先看一眼血魔，
                    # 低了就停在这里等复活/补血，绝不再点进战斗（每场只查一次，别拖到弹窗自己消失）
                    if not self._settle_checked:
                        if not self._guard_safe(stage, quick=True):
                            continue
                        self._settle_checked = True
                    self._settlement_done()

                else:
                    # 三态均未识别，短暂等待后重新判定
                    time.sleep(core.POLL_INTERVAL)
        except Exception as exc:     # 兜底：界面要能显示异常原因，线程不能静默死掉
            self.last_error = f"{self.label} 挂机循环异常退出：{exc}"
            log(self.last_error, color="red")
        finally:
            core.set_move_listener(None)

    # ---------- 控制 ----------

    def start(self) -> None:
        """启动本组后台挂机线程。"""
        self.stop_event.clear()
        self.pause_event.clear()
        self.pause_reason = ""
        self.stage = core.STAGE_UNKNOWN
        self.battle_count = 0
        self.battle_counts = {name: 0 for name in self.member_names}
        self.battles_since_locate = 0
        self._in_battle = False
        self.route_index = 0
        self._node_located_index = None
        self.shake_legs = None
        self.shake_leg_index = 0
        self.last_coord = None
        self.est_coord = None
        self.walk_home_target = None
        self.center_miss = 0
        # 开局不在中心点就先走回中心点：走回去之前不生成/不走那条 100 步随机路径
        self.center_returning = (self.center_start_gap is not None
                                 and self.center_start_gap > core.ROUTE_REACH_TOLERANCE)
        self.center_path = []
        self.center_path_index = 0
        self.hold_for_discard.clear()
        # 自动叠碎片：0 表示不叠；否则每个角色第一次叠碎片在打满 STACK_EVERY 场之后的下一场
        self.next_stack = ({name: core.STACK_EVERY for name in self.member_names}
                           if core.STACK_EVERY > 0 else {name: 0 for name in self.member_names})
        self._settle_clicked_count = None
        self._settle_attempts = 0
        self._settle_checked = False
        self._item_debt = None
        self.last_error = ""
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def pause(self, reason="") -> None:
        """暂停本组（reason 非空表示自动暂停的原因，显示在界面上）。"""
        self.pause_reason = reason
        self.pause_event.set()

    def _forget_coord_baseline(self, reason="") -> None:
        """作废坐标基准：下一次读到的真实坐标直接当新基准，不做跳变判断。

        暂停期间（尤其是被随机传送到远处、自己手动走回来这种）人物的位置不受脚本
        控制，暂停前留下的基准已经不可信。留着它，恢复后第一次定位会把「人已经
        走回来了」当成「又跳变了」，于是立刻再判一次随机传送、再暂停一次。
        """
        old = self.est_coord or self.last_coord
        if old is None:
            self.est_coord = None
            self.last_coord = None
            return
        self.est_coord = None
        self.last_coord = None
        self._reset_center_path()      # 路径起点已经不对了，重新生成
        self.battles_since_locate = 0
        log(f"[{self.label}] {reason}：作废暂停前的坐标 东 {old[0]} 南 {old[1]}，"
            f"下一步按实际画面重新定位（这段时间人物可能被手动移动过）", color="white")

    def resume(self) -> None:
        """继续本组。

        恢复前先把坐标基准作废：暂停期间人物可能被手动挪过（被传送后自己走回来），
        恢复后第一次定位只认实际画面，不会把「走回来了」误判成「又被传送了一次」。
        """
        if self.pause_event.is_set():
            self._forget_coord_baseline("继续执行")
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
    """丢卡调度：两种方案，互斥。

    - 定时（timer）：脚本开始后 first_interval 秒执行第一轮，之后每 interval 秒一轮；
    - 指定次数（battles）：每组各自计数，该组打满 battle_interval 场就给它丢一次卡。

    两种方案都只暂停「正在被丢卡的那一组」，其它组照常打怪；丢卡中途有别的组急着点结算
    进战斗时，丢卡流程会让出鼠标让它点完再回来继续（见 card_dropper._yield_for_urgent）。
    """

    def __init__(self, manager, first_interval=None, interval=None,
                 mode=card_dropper.DISCARD_MODE_TIMER, battle_interval=None):
        self.manager = manager
        self.mode = mode
        self.first_interval = float(
            card_dropper.DROP_FIRST_INTERVAL if first_interval is None else first_interval)
        self.interval = float(card_dropper.DROP_INTERVAL if interval is None else interval)
        self.battle_interval = max(1, int(battle_interval or card_dropper.DROP_BATTLE_INTERVAL))
        self.stop_event = threading.Event()
        self.thread = None
        self.next_run = None
        # {(组标识, 角色名): 该角色下一次该丢卡时的战斗场次}
        self.next_battle = {}

    def start(self) -> None:
        """启动调度线程。"""
        self.stop_event.clear()
        self.next_run = time.time() + self.first_interval
        self.next_battle = {(party.label, name): party.battle_counts.get(name, 0) + self.battle_interval
                           for party in self.manager.parties
                           for name in party.member_names}
        name = "定时丢卡" if self.mode == card_dropper.DISCARD_MODE_TIMER else "次数丢卡"
        self.thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """停止调度（若正在丢卡，等本轮收尾后退出，最多等 2 秒）。"""
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)

    def is_alive(self) -> bool:
        """调度线程是否还在运行。"""
        return self.thread is not None and self.thread.is_alive()

    def _paused(self) -> bool:
        """用户点了暂停：这一轮不丢卡（避免暂停脚本还去抢鼠标开背包）。"""
        return self.manager.paused_by_user.is_set()

    def _loop(self) -> None:
        """按选定方案触发丢卡，并把进度/上一轮结果写进 manager.discard_status。"""
        try:
            if self.mode == card_dropper.DISCARD_MODE_BATTLES:
                self._loop_battles()
            else:
                self._loop_timer()
        except Exception as exc:     # 兜底：丢卡线程不能静默死掉，原因写进界面状态
            log(f"丢卡线程异常退出：{exc}", color="red")
            self.manager.discard_status = f"丢卡异常：{exc}"

    def _loop_timer(self) -> None:
        """定时方案：每 interval 秒把所有窗口的卡都丢一遍。"""
        first_text = _format_seconds(self.first_interval)
        interval_text = _format_seconds(self.interval)
        self.manager.discard_status = f"首次丢卡 {first_text} 后，之后每 {interval_text} 一轮"
        while not self.stop_event.is_set():
            remain = self.next_run - time.time()
            if remain > 0:
                self.manager.discard_status = f"下次丢卡 {_format_seconds(remain)} 后"
                self.stop_event.wait(min(1.0, remain))
                continue

            # 用户暂停脚本时不丢卡：直接跳过本轮，把下一次排到一个周期之后
            if self._paused():
                self.manager.discard_status = "脚本已暂停，本轮跳过"
                self.next_run = time.time() + self.interval
                continue

            self.manager.discard_status = "丢卡中…"
            log("丢卡（定时）：开始本轮丢卡", color="yellow")
            summary = self.manager.discard_all(self.stop_event)
            if self.stop_event.is_set():
                break
            self.manager.discard_status = self._summary_text(summary)
            if summary.get("bag_lost") or summary.get("deferred"):
                # 有窗口丢卡被战斗打断 / 还在战斗里没能开包：这次没丢成，过一会儿补丢一次
                delay = int(card_dropper.DISCARD_RETRY_DELAY)
                reason = "被战斗打断" if summary.get("bag_lost") else "还有窗口正在战斗"
                log(f"丢卡（定时）：{reason}，这次没丢成，{delay} 秒后补丢一次", color="yellow")
                self.next_run = time.time() + card_dropper.DISCARD_RETRY_DELAY
                continue
            # 按固定周期推进；若一轮耗时超过周期，直接从现在起再算一个周期，避免连着补跑
            self.next_run += self.interval
            if self.next_run <= time.time():
                self.next_run = time.time() + self.interval

    def _loop_battles(self) -> None:
        """指定次数方案：每个角色各自计场次，谁打满了就丢谁的卡（同组的其它窗口照常打）。

        5 人 1 队时 5 个角色场次同步增长，会同时到点 → 等于「整队停下逐窗口丢」；
        5 人分 5 队时每个窗口独立到点 → 只停那一个窗口，别的窗口不受影响。

        同一时间只允许一组在丢卡：多组同时到点时，第一组直接开始丢，其余组挂起
        （不动它们的窗口、不影响它们继续打），把门槛顺延一场，等它们各自打完下一场
        再重新判断——那时若前面那组还在丢卡，就继续顺延，直到没人丢卡为止。
        """
        every = self.battle_interval
        self.manager.discard_status = f"每个角色每打 {every} 场战斗丢一次卡"
        while not self.stop_event.is_set():
            if self._paused():
                self.stop_event.wait(1.0)
                continue
            due = {}
            for party in self.manager.parties:
                for name in party.member_names:
                    key = (party.label, name)
                    if party.battle_counts.get(name, 0) >= self.next_battle.get(key, 0):
                        due.setdefault(party, []).append(name)
            if not due:
                self.stop_event.wait(0.5)
                continue
            started = False
            for party, names in due.items():
                if self.stop_event.is_set():
                    break
                who = "、".join(names)
                # 已经有一组开始丢了 / 别的组正在丢卡：本组挂起，顺延一场再判断
                if started or self.manager.discard_busy():
                    for name in names:
                        key = (party.label, name)
                        self.next_battle[key] = (
                            max(self.next_battle.get(key, 0),
                                party.battle_counts.get(name, 0) + 1))
                    self.manager.discard_status = f"{who} 到点，等正在丢卡的那组丢完再丢"
                    log(f"丢卡（按次数）：{who} 也到点了，但有队伍正在丢卡，"
                        f"本组先挂起继续战斗，打完下一场再判断", color="yellow")
                    continue
                started = True
                # 先把门槛推到下一轮，避免丢卡失败时反复重试同一批角色
                for name in names:
                    self.next_battle[(party.label, name)] = (
                        party.battle_counts.get(name, 0) + every)
                if not party.is_alive():
                    continue
                done = max(party.battle_counts.get(name, 0) for name in names)
                self.manager.discard_status = f"{who} 已战斗 {done} 场，丢卡中…"
                log(f"丢卡（按次数）：{who} 已各自战斗 {done} 场，开始丢这 {len(names)} 个窗口的卡",
                    color="yellow")
                summary = self.manager.discard_members(party, names, self.stop_event)
                if self.stop_event.is_set():
                    break
                self.manager.discard_status = self._summary_text(summary, prefix=f"{who} ")
                if summary.get("bag_lost") or summary.get("deferred"):
                    # 丢卡途中被战斗打断（背包被收走）/ 这组还在战斗里没能开包：顺延一场，打完下一场立刻补丢
                    for name in names:
                        key = (party.label, name)
                        self.next_battle[key] = party.battle_counts.get(name, 0) + 1
                    why = "丢卡途中被战斗打断" if summary.get("bag_lost") else "还在战斗画面里没能开包"
                    log(f"丢卡（按次数）：{who} {why}，这次没丢成，打完下一场立刻补丢", color="yellow")
                    self.manager.discard_status += f"（{why}，下一场补丢）"
                    continue
                for name in names:
                    self.next_battle[(party.label, name)] = (
                        party.battle_counts.get(name, 0) + every)

    @staticmethod
    def _summary_text(summary, prefix="") -> str:
        """把一轮丢卡的结果拼成界面上显示的一句话。"""
        now = time.strftime("%H:%M:%S")
        lost_note = ""
        if summary.get("bag_lost"):
            filed = "、".join(summary.get("lost_windows") or []) or "有窗口"
            lost_note = f"，{filed} 被战斗打断"
        elif summary.get("deferred"):
            lost_note = "，有窗口还在战斗里没能开包"
        text = (f"{prefix}上次丢卡 {now}：处理 {summary['windows']} 个窗口、"
                f"丢弃 {summary['success']} 格（两页）{lost_note}")
        log(f"丢卡：本轮结束，处理 {summary['windows']} 个窗口，丢弃 {summary['success']} 格"
            + ("（有窗口被战斗打断，稍后补丢）" if summary.get("bag_lost") else ""), color="green")
        return text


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
        # 是否正有一组在丢卡：同一时间只允许一组丢卡，其它到点的组挂起等下一场
        self._discard_busy = threading.Event()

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

            # 中心点模式：开局先核对起点离中心点多远。
            # 超过 CENTER_START_MAX_GAP 格说明起点太远、按路线走会走错，直接拒绝启动让用户自己走过去；
            # 在 10 格以内则记下来，启动后先走回中心点，再生成/开始那条 100 步随机路径。
            if core.WALK_MODE == core.MODE_CENTER:
                center_east, center_south = core.CENTER_POSITION
                gap = core.coord_distance(loc, (center_east, center_south))
                party.center_start_gap = gap
                if gap > core.CENTER_START_MAX_GAP:
                    raise core.SetupError(
                        f"中心点模式：{party.label} 队长「{party.leader_name}」当前坐标 "
                        f"东 {loc[0]} 南 {loc[1]}，离中心点（东 {center_east} 南 {center_south}）"
                        f"还有 {gap} 格，超过 {core.CENTER_START_MAX_GAP} 格。\n"
                        f"请先手动把这个角色走到中心点附近，再点「开始执行」。")
                if gap > core.ROUTE_REACH_TOLERANCE:
                    log(f"[{party.label}] 起点不在中心点（东 {loc[0]} 南 {loc[1]}，"
                        f"离中心点 {gap} 格），启动后先走回中心点，再开始随机走动", color="yellow")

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

        log(f"安全血魔：生命安全值 {core.HP_SAFE_VALUE}、最低魔法 {core.MP_SAFE_VALUE}、"
            f"补魔魔法 {core.mp_refill_value()}（0 表示不检查）", color="green")

    # ---------- 控制 ----------

    def start(self, enable_discard: bool = False,
              discard_first=None, discard_interval=None,
              discard_mode=card_dropper.DISCARD_MODE_TIMER,
              discard_battles=None) -> None:
        """启动所有组的挂机线程；enable_discard 为 True 时同时启动丢卡调度。

        :param discard_first: 首次丢卡延迟（秒，定时方案）；None 表示用默认 600 秒
        :param discard_interval: 丢卡间隔（秒，定时方案）；None 表示用默认 300 秒
        :param discard_mode: 丢卡方案 timer 定时 / battles 指定次数
        :param discard_battles: 指定次数方案：每多少场战斗丢一次；None 表示用默认值
        """
        self.stop_event.clear()
        core.reset_hp_mp_cache()          # 新一轮从零比较血蓝波动，不沿用上一轮的值
        log(f"重新定位：{core.locate_text()}")
        log(f"随机传送设置：{core.teleport_text()}")
        log(f"料理/血瓶：{core.item_text()}")
        log(f"叠碎片：{core.stack_text()}")
        self.discard_enabled = bool(enable_discard)
        for party in self.parties:
            party.start()
        if self.discard_enabled:
            self.start_discard_scheduler(discard_first, discard_interval,
                                         mode=discard_mode, battle_interval=discard_battles)
        else:
            self.discard_status = "未启用"

    def start_discard_scheduler(self, first_interval=None, interval=None,
                                mode=card_dropper.DISCARD_MODE_TIMER,
                                battle_interval=None) -> None:
        """启动丢卡：定时方案默认 10 分钟后首次、之后每 5 分钟一轮；次数方案每 N 场一组一次。"""
        if self.discard_scheduler is not None and self.discard_scheduler.is_alive():
            return
        self.discard_enabled = True
        self.discard_scheduler = DiscardScheduler(self, first_interval, interval,
                                                  mode=mode, battle_interval=battle_interval)
        self.discard_scheduler.start()
        if mode == card_dropper.DISCARD_MODE_BATTLES:
            log(f"丢卡已启动（指定次数）：每组每打满 "
                f"{self.discard_scheduler.battle_interval} 场战斗丢一次卡", color="green")
        else:
            log(f"丢卡已启动（定时）：首次在 {_format_seconds(self.discard_scheduler.first_interval)} 后执行，"
                f"之后每 {_format_seconds(self.discard_scheduler.interval)} 一轮", color="green")

    def drop_targets(self) -> list:
        """丢卡目标：所有已找到窗口的角色 [(组标识, 角色名, 窗口句柄), ...]。"""
        return [(label, name, hwnd) for label, name, hwnd in self.windows() if hwnd is not None]

    def _holds(self, parties=None) -> dict:
        """{组标识: 该组的「停手等丢卡」标记}，交给 card_dropper 在丢到该组时 set/clear。"""
        parties = self.parties if parties is None else parties
        return {party.label: party.hold_for_discard for party in parties}

    def discard_busy(self) -> bool:
        """是否正有一组在丢卡（按次数方案多组同时到点时，其它组要挂起等下一场）。"""
        return self._discard_busy.is_set()

    def _run_discard(self, targets, stop_event, parties=None) -> dict:
        """执行一轮丢卡并挂/摘「正在丢卡」标记；任何异常都保证标记被清掉。"""
        self._discard_busy.set()
        try:
            return card_dropper.discard_round(targets, stop_event or self.stop_event,
                                              holds=self._holds(parties))
        finally:
            self._discard_busy.clear()

    def discard_party(self, party, stop_event=None) -> dict:
        """只给某一组丢卡：该组停手，其余组照常打怪。"""
        targets = [(party.label, name, hwnd) for name, hwnd in party.members() if hwnd is not None]
        return self._run_discard(targets, stop_event, [party])

    def discard_members(self, party, names, stop_event=None) -> dict:
        """只给某一组里指定的这几个角色丢卡（按角色计场数时用）。"""
        wanted = set(names)
        targets = [(party.label, name, hwnd) for name, hwnd in party.members()
                   if hwnd is not None and name in wanted]
        return self._run_discard(targets, stop_event, [party])

    def discard_all(self, stop_event=None) -> dict:
        """给所有窗口丢卡（定时方案）：丢到哪一组就只停哪一组，其它组照常打。"""
        return self._run_discard(self.drop_targets(), stop_event, self.parties)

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
                        help=f"最低魔法，低于它按设置补料理或暂停本组，默认 {core.MP_SAFE_VALUE}"
                             f"（0 表示不检查）")
    parser.add_argument("--mp-refill", dest="mp_refill", type=int,
                        help=f"补魔魔法：自动吃料理时把魔法低于它的人全补一遍，"
                             f"默认 {core.MP_REFILL_VALUE}（0 表示同最低魔法）")
    parser.add_argument("--discard", action="store_true",
                        help="启用定时丢卡（默认不启用）")
    parser.add_argument("--locate-every", dest="locate_every", type=int, default=core.LOCATE_EVERY,
                        help=f"每几次战斗重新定位一次（0 表示不重新定位，只在路线端点定位；"
                             f"其余 {core.LOCATE_EVERY_MIN + 1}~{core.LOCATE_EVERY_MAX}），"
                             f"默认 {core.LOCATE_EVERY}")
    parser.add_argument("--locate-mode", dest="locate_mode",
                        choices=(core.LOCATE_MODE_WAIT, core.LOCATE_MODE_CLICK),
                        default=core.LOCATE_MODE,
                        help="重新定位时怎么让结算画面过去：wait 等它自己消失（默认）/ click 点击窗口中央")
    parser.add_argument("--route-tolerance", dest="route_tolerance", type=int,
                        default=core.ROUTE_REACH_TOLERANCE,
                        help=f"判定到达路线端点的容差（{core.ROUTE_TOLERANCE_MIN}~"
                             f"{core.ROUTE_TOLERANCE_MAX} 格），默认 {core.ROUTE_REACH_TOLERANCE}")
    parser.add_argument("--center-miss-limit", dest="center_miss_limit", type=int,
                        default=core.CENTER_MISS_LIMIT,
                        help=f"中心点模式连续几次走位没进战斗就强制定位并回中心点"
                             f"（{core.CENTER_MISS_MIN}~{core.CENTER_MISS_MAX}），"
                             f"默认 {core.CENTER_MISS_LIMIT}")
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
    if args.locate_every < core.LOCATE_EVERY_MIN or args.locate_every > core.LOCATE_EVERY_MAX:
        parser.error(f"--locate-every 取值范围是 {core.LOCATE_EVERY_MIN}~{core.LOCATE_EVERY_MAX}"
                     f"（0 表示不重新定位）")
    if args.route_tolerance < core.ROUTE_TOLERANCE_MIN or args.route_tolerance > core.ROUTE_TOLERANCE_MAX:
        parser.error(f"--route-tolerance 取值范围是 {core.ROUTE_TOLERANCE_MIN}~{core.ROUTE_TOLERANCE_MAX}")
    if args.center_miss_limit < core.CENTER_MISS_MIN or args.center_miss_limit > core.CENTER_MISS_MAX:
        parser.error(f"--center-miss-limit 取值范围是 {core.CENTER_MISS_MIN}~{core.CENTER_MISS_MAX}")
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
                       mp_refill=args.mp_refill,
                       mode=args.mode, route_points=route_points,
                       locate_every=args.locate_every, locate_mode=args.locate_mode,
                       route_tolerance=args.route_tolerance,
                       center_miss_limit=args.center_miss_limit,
                       teleport=args.teleport,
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
