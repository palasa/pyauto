"""auto_fight_anywhere 的启动界面：选编队、填角色名、选走动模式、开始/暂停/继续/停止。

界面结构（用标签页分页，开始执行/停止按钮固定在标签页之外的底部）：
    第 1 页「预设与编队」：选择预设（内置「坎村1」/「自定义」，选预设会填好三页里的全部设置）、
                          编队方式（5人1队 / 2人1队×2队 / 2人1队×3队 / 3人1队×2队 / 每人1队×5队 / 每人1队×6队）、
                          角色名（最多 6 个槽位，按所选编队的窗口数启用，顺序即分组成员顺序）
    第 2 页「走动设置」：走动模式（中心点模式 / 路线模式）、行走范围（1~10）、
                        中心坐标（东、南）、路线坐标（A~D，路线模式下按 A→B→C→D→A 循环）
    第 3 页「安全与定时」：安全血魔（生命/魔法，低于该值暂停对应队伍，0 表示不检查）、
                          结算跳过（是否点击中心点跳过 + 每 N 次战斗跳过 M 次）、
                          随机传送（是否有随机传送 + 暂停等人工走回 / 自动走回原位置 + 走回方案下拉）、
                          定时丢卡（开关 + 首次时间 + 间隔，单位分钟）
    第 4 页「运行状态」：当前坐标、队伍状态（每队一行）、角色血魔表（最多 6 行，生命绿、魔法蓝）
    第 5 页「运行日志」：print 出来的所有信息，自动向上滚动
    底部（标签页之外）：开始执行 → 暂停 → 继续、停止；状态栏（已运行时长、总战斗次数、运行状态、丢卡状态）

挂机逻辑全在 auto_fight_anywhere.py，公共能力在 fight_core.py，丢卡在 card_dropper.py，本文件只负责界面与状态机。
"""

import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import auto_fight_anywhere as runner
import card_dropper
import fight_core as core
import fight_presets as presets_lib
from window_utils import find_game_windows

# 编队下拉的取值（名称即 auto_fight_anywhere.PARTY_PRESETS 里的名称）
PRESET_OPTIONS = runner.preset_names()
# 走动范围下拉取值
RANGE_OPTIONS = tuple(str(n) for n in range(1, 11))
# 路线模式抖动数值下拉菜单：1~5 格
SHAKE_OPTIONS = tuple(str(n) for n in range(1, core.ROUTE_SHAKE_MAX_RANGE + 1))
# 定时丢卡的默认时间（分钟），取自 card_dropper 的秒级默认值
DISCARD_FIRST_MINUTES = card_dropper.DROP_FIRST_INTERVAL // 60
DISCARD_INTERVAL_MINUTES = card_dropper.DROP_INTERVAL // 60

# 预设下拉：内置预设 + 用户保存的预设 + 自定义（自定义表示手动填下面各项，不覆盖当前输入）
PRESET_CHOICES = presets_lib.preset_names() + ("自定义",)
# 默认选中的预设
DEFAULT_PRESET_NAME = "坎村1"
# 结算跳过的默认策略：点击跳过，每 10 次战斗跳过 5 次（其余等结算自动消失）
SETTLE_SKIP_DEFAULT = core.SETTLE_SKIP_ENABLED
SETTLE_EVERY_DEFAULT = core.SETTLE_SKIP_EVERY
SETTLE_TIMES_DEFAULT = core.SETTLE_SKIP_TIMES
# 随机传送默认设置：默认关（只有部分挂机点会有），被传送后默认自动走回原位置
TELEPORT_DEFAULT = core.TELEPORT_ENABLED
TELEPORT_HANDLE_DEFAULT = core.TELEPORT_HANDLE
# 被传送后走回原位置的方案：默认坎村（走法同 money_kannabela.py），下拉可换
WALK_BACK_PLAN_DEFAULT = core.WALK_BACK_PLAN
WALK_BACK_PLAN_OPTIONS = core.WALK_BACK_PLAN_OPTIONS
# 界面最多显示 / 支持的窗口数
MAX_SLOTS = runner.MAX_WINDOWS
# 状态刷新周期（毫秒）
STATUS_REFRESH_MS = 1000
# 角色血魔表读取周期（秒）
HPMP_READ_INTERVAL = 2.0
# 血魔表配色：生命绿色、魔法蓝色
HP_COLOR = "#0a7d32"
MP_COLOR = "#1f5fd0"
# 运行日志页：多久把队列里的日志搬进文本框一次（毫秒），最多保留多少行
LOG_POLL_MS = 200
LOG_MAX_LINES = 2000
# 自适应窗口高度时多留的像素余量（避免四舍五入把底部状态栏压掉一行）
WINDOW_HEIGHT_MARGIN = 10


class _GuiLogTee:
    """劫持标准输出：原来的控制台/文件照旧写入，同时把每行塞进队列给「运行日志」页。"""

    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

    def __init__(self, original, sink):
        self._original = original
        self._sink = sink

    def set_sink(self, sink):
        """界面重建时换一个日志队列，避免旧窗口关闭后还往旧队列写。"""
        self._sink = sink

    def write(self, text):
        self._original.write(text)
        cleaned = self._ANSI_RE.sub("", text)
        for line in cleaned.splitlines():
            if line.strip():
                self._sink.put(line)

    def flush(self):
        self._original.flush()

    def isatty(self):
        return getattr(self._original, "isatty", lambda: False)()


def install_log_capture(sink):
    """把当前标准输出包一层日志转存；已经包过就只换队列，不重复嵌套。"""
    current = sys.stdout
    if isinstance(current, _GuiLogTee):
        current.set_sink(sink)
    else:
        sys.stdout = _GuiLogTee(current, sink)


def discover_names():
    """列出已打开的游戏客户端窗口角色名（排除浏览器/登录器等同名窗口）。"""
    names = []
    for _hwnd, name in find_game_windows():
        if name and name not in names:
            names.append(name)
    return names


def format_duration(seconds):
    """把秒数格式化为 HH:MM:SS。"""
    seconds = int(max(0, seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class FightAnywhereApp:
    """界面状态机：空闲 -> 运行中 <-> 暂停中 -> 停止中 -> 空闲。

    运行中每组按自己的画面阶段显示等待中/战斗中/结算中；某组血魔不足会自动暂停该组，
    其他组照常挂机；点「暂停」暂停全部组，点「继续」恢复全部组，点「停止」结束本轮。
    """

    def __init__(self, root):
        self.root = root
        self.state = "idle"              # idle / running / paused / stopping
        self.inputs_enabled = True
        self.manager = None              # 运行时由后台线程创建
        self.worker = None
        self.completed = False
        self.fail_reason = None
        self.enable_discard = False       # 本轮是否启用定时丢卡（点开始执行时按勾选状态记录）
        self.discard_first_seconds = DISCARD_FIRST_MINUTES * 60
        self.discard_interval_seconds = DISCARD_INTERVAL_MINUTES * 60
        self.elapsed_base = 0.0
        self.run_start = None
        self.sizes = runner.preset_sizes(PRESET_OPTIONS[0]) or (2, 2)

        root.title("任意编队自动遇敌挂机")
        root.resizable(False, False)

        # ---- 运行日志：把 print 输出同步到「运行日志」页 ----
        self._log_queue = queue.Queue()
        install_log_capture(self._log_queue)
        self._log_job = None

        # ---- 底部状态栏：已运行 | 已战斗 | 状态 ----
        self.time_var = tk.StringVar(value="00:00:00")
        self.battle_var = tk.StringVar(value="0次")
        self.state_var = tk.StringVar(value="未开始")
        status_frame = tk.Frame(root, bd=0, relief=tk.FLAT)
        status_frame.pack(side="bottom", fill="x")
        ttk.Label(status_frame, text="已运行：").pack(side="left")
        ttk.Label(status_frame, textvariable=self.time_var, padding=(0, 3)).pack(side="left")
        ttk.Separator(status_frame, orient="vertical").pack(side="left", fill="y", padx=4)
        ttk.Label(status_frame, text="已战斗：").pack(side="left")
        ttk.Label(status_frame, textvariable=self.battle_var, padding=(0, 3)).pack(side="left")
        ttk.Separator(status_frame, orient="vertical").pack(side="left", fill="y", padx=4)
        ttk.Label(status_frame, text="状态：").pack(side="left")
        ttk.Label(status_frame, textvariable=self.state_var, padding=(0, 3)).pack(side="left")
        ttk.Separator(status_frame, orient="vertical").pack(side="left", fill="y", padx=4)
        ttk.Label(status_frame, text="丢卡：").pack(side="left")
        self.discard_status_var = tk.StringVar(value="未启用")
        # 固定宽度，丢卡状态文字在“下次 04:12 后 / 上次丢卡 20:31…”之间变化时窗口宽度不变
        ttk.Label(status_frame, textvariable=self.discard_status_var, width=34, anchor="w",
                  padding=(0, 3)).pack(side="left")

        # ---- 角色血魔表与队伍状态在「运行状态」页创建（见下方 page4）----

        # 血魔数据：{(组标识, 角色名): (当前生命, 最大生命, 当前魔法, 最大魔法)}
        self.hpmp_snapshot = {}
        self._hpmp_stop = threading.Event()
        self._hpmp_thread = threading.Thread(target=self._hpmp_loop, daemon=True)
        self._hpmp_thread.start()

        # ---- 底部按钮（在标签页之外）----
        button_frame = ttk.Frame(root, padding=(16, 8, 16, 4))
        button_frame.pack(side="bottom", fill="x")
        button_frame.columnconfigure(0, weight=1)
        self.start_btn = ttk.Button(button_frame, text="开始执行", command=self.on_start_or_pause)
        self.start_btn.grid(row=0, column=0, sticky="ew")
        self.stop_btn = ttk.Button(button_frame, text="停止", width=8, command=self._stop,
                                   state="disabled")
        self.stop_btn.grid(row=0, column=1, sticky="e", padx=(8, 0))

        # ---- 标签页：设置放前三页，运行状态与日志各占一页 ----
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(10, 6))

        # ---- 第一页：选择预设 / 编队方式 / 角色名 ----
        form = ttk.Frame(self.notebook, padding=14)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="预设与编队")

        # 第 1 行：选择预设（内置「坎村1」一键填表，或自定义手填）
        ttk.Label(form, text="选择预设：").grid(row=0, column=0, sticky="w", pady=4)
        chooser_frame = ttk.Frame(form)
        chooser_frame.grid(row=0, column=1, sticky="w", pady=4)
        self.chooser_combo = ttk.Combobox(chooser_frame, width=12, values=PRESET_CHOICES,
                                          state="readonly")
        self.chooser_combo.set(DEFAULT_PRESET_NAME)
        self.chooser_combo.pack(side="left")
        self.chooser_combo.bind("<<ComboboxSelected>>",
                                lambda _event: self._on_chooser_change())
        self.save_preset_btn = ttk.Button(chooser_frame, text="保存为预设…",
                                          command=self._on_save_preset)
        self.save_preset_btn.pack(side="left", padx=(10, 0))
        ttk.Label(chooser_frame, text="（选预设会一次性填好三页里的全部设置）",
                  foreground="#666666").pack(side="left", padx=(10, 0))

        # 第 2 行：编队方式
        ttk.Label(form, text="编队方式：").grid(row=1, column=0, sticky="w", pady=4)
        preset_frame = ttk.Frame(form)
        preset_frame.grid(row=1, column=1, sticky="w", pady=4)
        self.preset_combo = ttk.Combobox(preset_frame, width=24, values=PRESET_OPTIONS,
                                         state="readonly")
        self.preset_combo.set(PRESET_OPTIONS[0])
        self.preset_combo.pack(side="left")
        self.preset_combo.bind("<<ComboboxSelected>>", lambda _event: self._on_preset_change())
        self.need_var = tk.StringVar(value="")
        ttk.Label(preset_frame, textvariable=self.need_var, foreground="#666666").pack(
            side="left", padx=(10, 0))

        # 第 2 行：角色名（6 个槽位，两行三列）
        ttk.Label(form, text="角色名：").grid(row=2, column=0, sticky="w", pady=4)
        names_frame = ttk.Frame(form)
        names_frame.grid(row=2, column=1, sticky="w", pady=4)
        self.name_slots = []
        detected = discover_names()
        for index in range(MAX_SLOTS):
            row, col = divmod(index, 3)
            cell = ttk.Frame(names_frame)
            cell.grid(row=row, column=col, sticky="w", padx=(0, 14), pady=(0, 3))
            ttk.Label(cell, text=f"{index + 1}.").pack(side="left")
            combo = ttk.Combobox(cell, width=10,
                                 values=detected + [""] if detected else [""])
            combo.pack(side="left")
            if index < len(detected):
                combo.set(detected[index])
            self.name_slots.append(combo)

        # ---- 第二页：走动模式 / 行走范围 / 中心坐标 / 路线坐标 ----
        form = ttk.Frame(self.notebook, padding=14)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="走动设置")

        # 第 1 行：中心点模式 + 中心坐标 + 行走范围
        ttk.Label(form, text="").grid(row=0, column=0, sticky="w", pady=4)
        center_frame = ttk.Frame(form)
        center_frame.grid(row=0, column=1, sticky="w", pady=4)
        self.mode_var = tk.StringVar(value=core.MODE_CENTER)
        ttk.Radiobutton(center_frame, text="中心点模式", value=core.MODE_CENTER,
                        variable=self.mode_var, command=self._on_mode_change).pack(side="left")
        ttk.Separator(center_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        digits_only = (self.root.register(self._validate_digits), "%P")
        ttk.Label(center_frame, text="中心坐标 东").pack(side="left")
        self.east_entry = ttk.Entry(center_frame, width=4, validate="key",
                                    validatecommand=digits_only)
        self.east_entry.insert(0, str(core.CENTER_POSITION[0]))
        self.east_entry.pack(side="left", padx=(4, 10))
        ttk.Label(center_frame, text="南").pack(side="left")
        self.south_entry = ttk.Entry(center_frame, width=4, validate="key",
                                     validatecommand=digits_only)
        self.south_entry.insert(0, str(core.CENTER_POSITION[1]))
        self.south_entry.pack(side="left", padx=(4, 10))
        ttk.Separator(center_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Label(center_frame, text="行走范围：").pack(side="left")
        self.range_combo = ttk.Combobox(center_frame, width=4, values=RANGE_OPTIONS,
                                        state="readonly")
        self.range_combo.set(str(core.RANDOM_MOVE_SIZE))
        self.range_combo.pack(side="left", padx=(4, 0))

        # 第 2 行：路线模式 + 路线抖动 + 抖动数值（勾上抖动才把每趟直线的点逐个随机偏移）
        ttk.Label(form, text="").grid(row=1, column=0, sticky="w", pady=4)
        route_mode_frame = ttk.Frame(form)
        route_mode_frame.grid(row=1, column=1, sticky="w", pady=4)
        ttk.Radiobutton(route_mode_frame, text="路线模式", value=core.MODE_ROUTE,
                        variable=self.mode_var, command=self._on_mode_change).pack(side="left")
        ttk.Separator(route_mode_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        self.shake_var = tk.BooleanVar(value=core.ROUTE_SHAKE_ENABLED)
        self.shake_check = ttk.Checkbutton(route_mode_frame, text="路线抖动",
                                           variable=self.shake_var,
                                           command=self._on_shake_change)
        self.shake_check.pack(side="left")
        ttk.Label(route_mode_frame, text="抖动数值：").pack(side="left", padx=(8, 0))
        self.shake_range_combo = ttk.Combobox(route_mode_frame, width=4, values=SHAKE_OPTIONS,
                                              state="readonly")
        self.shake_range_combo.set(str(core.ROUTE_SHAKE_RANGE))
        self.shake_range_combo.pack(side="left", padx=(4, 0))

        # 第 3 行：路线坐标（A~D 两行两列）
        ttk.Label(form, text="路线坐标：").grid(row=2, column=0, sticky="w", pady=4)
        route_frame = ttk.Frame(form)
        route_frame.grid(row=2, column=1, sticky="w", pady=4)
        self.route_entries = []
        for index, tag in enumerate("ABCD"):
            row, col = divmod(index, 2)
            cell = ttk.Frame(route_frame)
            cell.grid(row=row, column=col, sticky="w", padx=(0, 24), pady=(0, 3))
            ttk.Label(cell, text=f"{tag} 东").pack(side="left")
            route_east = ttk.Entry(cell, width=4, validate="key", validatecommand=digits_only)
            route_east.pack(side="left", padx=(4, 8))
            ttk.Label(cell, text="南").pack(side="left")
            route_south = ttk.Entry(cell, width=4, validate="key", validatecommand=digits_only)
            route_south.pack(side="left", padx=(4, 0))
            self.route_entries.append((route_east, route_south))

        # ---- 第三页：安全血魔 / 结算跳过 / 随机传送 / 定时丢卡 ----
        form = ttk.Frame(self.notebook, padding=14)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="安全与定时")

        # 第 1 行：安全血魔
        ttk.Label(form, text="安全血魔：").grid(row=0, column=0, sticky="w", pady=4)
        safe_frame = ttk.Frame(form)
        safe_frame.grid(row=0, column=1, sticky="w", pady=4)
        safe_digits = (self.root.register(self._validate_safe_value), "%P")
        ttk.Label(safe_frame, text="生命").pack(side="left")
        self.hp_safe_entry = ttk.Entry(safe_frame, width=6, validate="key", validatecommand=safe_digits)
        self.hp_safe_entry.insert(0, str(core.HP_SAFE_VALUE))
        self.hp_safe_entry.pack(side="left", padx=(6, 16))
        ttk.Label(safe_frame, text="魔法").pack(side="left")
        self.mp_safe_entry = ttk.Entry(safe_frame, width=6, validate="key", validatecommand=safe_digits)
        self.mp_safe_entry.insert(0, str(core.MP_SAFE_VALUE))
        self.mp_safe_entry.pack(side="left", padx=(6, 0))
        ttk.Label(safe_frame, text="（低于该值暂停对应队伍，0 表示不检查）",
                  foreground="#666666").pack(side="left", padx=(12, 0))

        # 第 3 行：随机传送（是否有随机传送 + 暂停等人工走回 / 自动走回原位置 + 走回方案下拉）
        ttk.Label(form, text="随机传送：").grid(row=2, column=0, sticky="w", pady=4)
        teleport_frame = ttk.Frame(form)
        teleport_frame.grid(row=2, column=1, sticky="w", pady=4)
        self.teleport_var = tk.BooleanVar(value=TELEPORT_DEFAULT)
        self.teleport_check = ttk.Checkbutton(teleport_frame, text="该挂机点有随机传送",
                                              variable=self.teleport_var,
                                              command=self._on_teleport_change)
        self.teleport_check.pack(side="left")
        self.teleport_mode_var = tk.StringVar(value=TELEPORT_HANDLE_DEFAULT)
        # 顺序：先「暂停等人工走回」，再「传送后自动走回原位置」
        self.teleport_manual_radio = ttk.Radiobutton(teleport_frame, text="暂停等人工走回",
                                                     value=core.TELEPORT_MANUAL,
                                                     variable=self.teleport_mode_var)
        self.teleport_manual_radio.pack(side="left", padx=(12, 0))
        self.teleport_auto_radio = ttk.Radiobutton(teleport_frame, text="传送后自动走回原位置",
                                                   value=core.TELEPORT_AUTO,
                                                   variable=self.teleport_mode_var)
        self.teleport_auto_radio.pack(side="left", padx=(8, 0))
        ttk.Label(teleport_frame, text="走回方案：").pack(side="left", padx=(12, 0))
        self.walk_back_plan_var = tk.StringVar(value=WALK_BACK_PLAN_DEFAULT)
        self.walk_back_plan_combo = ttk.Combobox(teleport_frame,
                                                 textvariable=self.walk_back_plan_var,
                                                 values=WALK_BACK_PLAN_OPTIONS,
                                                 state="readonly", width=6)
        self.walk_back_plan_combo.pack(side="left")

        # 第 2 行：结算跳过策略（避免两次战斗间隔太短触发服务器踢线）
        ttk.Label(form, text="结算跳过：").grid(row=1, column=0, sticky="w", pady=4)
        settle_frame = ttk.Frame(form)
        settle_frame.grid(row=1, column=1, sticky="w", pady=4)
        self.settle_skip_var = tk.BooleanVar(value=SETTLE_SKIP_DEFAULT)
        self.settle_skip_check = ttk.Checkbutton(settle_frame, text="点击中心点跳过结算",
                                                 variable=self.settle_skip_var,
                                                 command=self._on_settle_skip_change)
        self.settle_skip_check.pack(side="left")
        self.count_digits = (self.root.register(self._validate_count), "%P")
        ttk.Label(settle_frame, text="每").pack(side="left", padx=(12, 0))
        self.settle_every_entry = ttk.Entry(settle_frame, width=4, validate="key",
                                            validatecommand=self.count_digits)
        self.settle_every_entry.insert(0, str(SETTLE_EVERY_DEFAULT))
        self.settle_every_entry.pack(side="left", padx=(4, 2))
        ttk.Label(settle_frame, text="次战斗跳过").pack(side="left")
        self.settle_times_entry = ttk.Entry(settle_frame, width=4, validate="key",
                                            validatecommand=self.count_digits)
        self.settle_times_entry.insert(0, str(SETTLE_TIMES_DEFAULT))
        self.settle_times_entry.pack(side="left", padx=(4, 2))
        ttk.Label(settle_frame, text="次，其余等结算自动消失", foreground="#666666").pack(
            side="left", padx=(8, 0))

        # 第 4 行：定时丢卡开关 + 首次/间隔时间（分钟）
        self.discard_var = tk.BooleanVar(value=False)
        ttk.Label(form, text="定时丢卡：").grid(row=3, column=0, sticky="w", pady=4)
        discard_frame = ttk.Frame(form)
        discard_frame.grid(row=3, column=1, sticky="w", pady=4)
        self.discard_check = ttk.Checkbutton(discard_frame, text="开启", variable=self.discard_var)
        self.discard_check.pack(side="left")
        self.minute_digits = (self.root.register(self._validate_minutes), "%P")
        ttk.Label(discard_frame, text="首次").pack(side="left", padx=(12, 0))
        self.discard_first_entry = ttk.Entry(discard_frame, width=4, validate="key",
                                             validatecommand=self.minute_digits)
        self.discard_first_entry.insert(0, str(DISCARD_FIRST_MINUTES))
        self.discard_first_entry.pack(side="left", padx=(4, 2))
        ttk.Label(discard_frame, text="分钟").pack(side="left")
        ttk.Label(discard_frame, text="间隔").pack(side="left", padx=(12, 0))
        self.discard_interval_entry = ttk.Entry(discard_frame, width=4, validate="key",
                                                validatecommand=self.minute_digits)
        self.discard_interval_entry.insert(0, str(DISCARD_INTERVAL_MINUTES))
        self.discard_interval_entry.pack(side="left", padx=(4, 2))
        ttk.Label(discard_frame, text="分钟").pack(side="left")
        ttk.Label(discard_frame, text="（首次按脚本开始计时）", foreground="#666666").pack(
            side="left", padx=(10, 0))

        # ---- 第四页：运行状态（队长坐标、队伍状态各两栏并排，下面角色血魔表）----
        status_page = ttk.Frame(self.notebook, padding=(12, 8))
        self.notebook.add(status_page, text="运行状态")

        top_frame = ttk.Frame(status_page)
        top_frame.pack(fill="x")

        # 左边：每队一行队长坐标 + 目标坐标（没有的队伍留空占位）
        coord_frame = ttk.Frame(top_frame)
        coord_frame.pack(side="left", anchor="n")
        ttk.Label(coord_frame, text="队长坐标：").pack(anchor="w")
        self.coord_vars = []
        self.coord_cache = {}      # {组名: (东, 南)}，战斗/结算画面不读坐标，保持上次显示
        for _ in range(MAX_SLOTS):
            var = tk.StringVar(value="")
            ttk.Label(coord_frame, textvariable=var, anchor="w", width=44).pack(fill="x")
            self.coord_vars.append(var)

        # 右边：队伍状态（按 MAX_SLOTS 行占位，队伍数量变化时不挤动下面的表）
        party_frame = ttk.Frame(top_frame)
        party_frame.pack(side="left", anchor="n", padx=(16, 0))
        ttk.Label(party_frame, text="队伍状态：").pack(anchor="w")
        self.party_var = tk.StringVar(value="")
        ttk.Label(party_frame, textvariable=self.party_var, justify="left", anchor="w",
                  width=40).pack(fill="x")

        # 血魔表：分左右两栏，每栏 3 个角色，行数减半
        table_frame = ttk.Frame(status_page)
        table_frame.pack(fill="x", pady=(6, 0))
        ttk.Label(table_frame, text="角色血魔：").grid(row=0, column=0, columnspan=6, sticky="w",
                                                      pady=(0, 2))
        self.hpmp_cells = []
        half = MAX_SLOTS // 2
        for block in range(2):
            block_frame = ttk.Frame(table_frame)
            block_frame.grid(row=1, column=block, sticky="nw", padx=(0, 14) if block == 0 else 0)
            for col, text in enumerate(("队伍/角色", "生命", "魔法")):
                ttk.Label(block_frame, text=text, width=16 if col == 0 else 10,
                          anchor="w" if col == 0 else "center").grid(row=0, column=col,
                                                                     sticky="ew")
            for row in range(half):
                index = block * half + row
                name_lbl = ttk.Label(block_frame, text="", width=16, anchor="w")
                hp_lbl = ttk.Label(block_frame, text="", width=10, anchor="center",
                                   foreground=HP_COLOR)
                mp_lbl = ttk.Label(block_frame, text="", width=10, anchor="center",
                                   foreground=MP_COLOR)
                name_lbl.grid(row=1 + row, column=0, sticky="ew")
                hp_lbl.grid(row=1 + row, column=1, sticky="ew")
                mp_lbl.grid(row=1 + row, column=2, sticky="ew")
                self.hpmp_cells.append((name_lbl, hp_lbl, mp_lbl))
            block_frame.columnconfigure(0, weight=1)

        # ---- 第五页：运行日志（print 出来的所有信息，自动向上滚动）----
        log_page = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(log_page, text="运行日志")
        log_scroll = ttk.Scrollbar(log_page, orient="vertical")
        log_scroll.pack(side="right", fill="y")
        self.log_text = tk.Text(log_page, height=10, width=76, wrap="none",
                                state="disabled", font=("Consolas", 9),
                                yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.config(command=self.log_text.yview)

        self._apply_preset(DEFAULT_PRESET_NAME)     # 默认填入内置「坎村1」
        # 先按 6 行占好队伍状态的高度，文字变化时不会挤动别的控件
        self._set_party_text(self._plan_lines())

        # 窗口宽度固定一次（避免坐标文字变长时横向伸缩），高度按当前标签页内容自动贴合
        root.update_idletasks()
        self._win_width = root.winfo_reqwidth()
        self._chrome_height = root.winfo_reqheight() - self.notebook.winfo_reqheight()
        self._tab_bar_height = self.notebook.winfo_reqheight() - max(
            root.nametowidget(tab).winfo_reqheight() for tab in self.notebook.tabs())
        self._fit_window_height()
        self.notebook.bind("<<NotebookTabChanged>>", lambda _event: self._fit_window_height())

        self._refresh_job = None
        self.refresh_stats()
        self._drain_log()

    def _fit_window_height(self):
        """按当前标签页的实际内容调整窗口高度：不留空白，也不裁掉内容（宽度始终不变）。"""
        page = self.root.nametowidget(self.notebook.select())
        height = (self._chrome_height + self._tab_bar_height + page.winfo_reqheight()
                  + WINDOW_HEIGHT_MARGIN)
        self.root.geometry(f"{self._win_width}x{height}")

    # ============ 运行日志页 ============

    def _drain_log(self):
        """把队列里的 print 日志搬进文本框，并始终滚到最新一行（内容不断往上走）。"""
        lines = []
        while True:
            try:
                lines.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        if lines:
            self.log_text.config(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            total = int(self.log_text.index("end-1c").split(".")[0])
            if total > LOG_MAX_LINES:
                self.log_text.delete("1.0", f"{total - LOG_MAX_LINES + 1}.0")
            self.log_text.config(state="disabled")
            self.log_text.see("end")
        self._log_job = self.root.after(LOG_POLL_MS, self._drain_log)

    # ============ 输入校验 ============

    def _validate_digits(self, proposed):
        """坐标输入框只允许数字（允许短暂为空，点开始执行时才校验是否为正整数）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 3)

    def _validate_safe_value(self, proposed):
        """安全血魔输入框：只允许数字，最多 4 位（0 表示不检查该项）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 4)

    def _validate_minutes(self, proposed):
        """丢卡时间输入框：只允许数字，最多 4 位（单位分钟）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 4)

    def _validate_count(self, proposed):
        """结算跳过的次数输入框：只允许数字，最多 3 位。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 3)

    def _on_settle_skip_change(self):
        """勾选/取消“点击跳过结算”时，联动两个次数输入框是否可编辑。"""
        enabled = self.inputs_enabled and bool(self.settle_skip_var.get())
        state = "normal" if enabled else "disabled"
        self.settle_every_entry.config(state=state)
        self.settle_times_entry.config(state=state)

    def _on_teleport_change(self):
        """勾选/取消“该挂机点有随机传送”时，联动两种处理方式与走回方案是否可以选。"""
        enabled = self.inputs_enabled and bool(self.teleport_var.get())
        state = "normal" if enabled else "disabled"
        self.teleport_auto_radio.config(state=state)
        self.teleport_manual_radio.config(state=state)
        self.walk_back_plan_combo.config(state="readonly" if enabled else "disabled")

    def _set_entry(self, entry, value):
        """把输入框内容替换成 value（空字符串表示清空）。

        输入框当前是灰显（例如路线模式下的中心坐标）时也要能写进去：
        预设/联动改值不应该因为控件被锁住而写不进去，写完再把灰显恢复。
        """
        state = str(entry.cget("state"))
        if state == "disabled":
            entry.config(state="normal")
        entry.delete(0, "end")
        if value != "":
            entry.insert(0, str(value))
        if state == "disabled":
            entry.config(state="disabled")

    def _on_chooser_change(self):
        """切换预设下拉：选到预设（内置或用户保存的）时一键填表；选「自定义」保持当前输入。"""
        name = self.chooser_combo.get()
        if presets_lib.get_preset(name) is not None and self.inputs_enabled:
            self._apply_preset(name)

    def _refresh_preset_choices(self, select=None):
        """重新读一遍预设列表（内置 + 用户保存），可选地把下拉切到指定预设。"""
        names = tuple(presets_lib.preset_names()) + ("自定义",)
        self.chooser_combo.config(values=names)
        if select:
            self.chooser_combo.set(select)
        elif self.chooser_combo.get() not in names:
            self.chooser_combo.set(DEFAULT_PRESET_NAME)

    def _apply_preset(self, name):
        """把预设填进表单：预设覆盖「开始执行」以上的全部设置（三页都填）。

        编队、角色名、走动模式、中心/范围、路线、安全血魔、结算跳过、随机传送（含走回方案）、
        定时丢卡全部按预设覆盖；预设里没写的字段退回界面默认值，避免残留上一套预设的设置。
        """
        data = presets_lib.get_preset(name)
        if not data:
            return
        self.preset_combo.set(data["preset"])
        self._on_preset_change()

        for index, member in enumerate(data["names"][:MAX_SLOTS]):
            self.name_slots[index].set(member)

        self._set_entry(self.east_entry, data["center"][0])
        self._set_entry(self.south_entry, data["center"][1])
        self.range_combo.set(str(data["range"]))
        self.shake_var.set(bool(data.get("shake", core.ROUTE_SHAKE_ENABLED)))
        self.shake_range_combo.set(str(data.get("shake_range", core.ROUTE_SHAKE_RANGE)))

        route_points = list(data["route"])[:len(self.route_entries)]
        for index, (east_entry, south_entry) in enumerate(self.route_entries):
            if index < len(route_points):
                self._set_entry(east_entry, route_points[index][0])
                self._set_entry(south_entry, route_points[index][1])
            else:
                self._set_entry(east_entry, "")
                self._set_entry(south_entry, "")

        self.mode_var.set(data["mode"])
        self._set_entry(self.hp_safe_entry, data["hp_safe"])
        self._set_entry(self.mp_safe_entry, data["mp_safe"])

        # 结算跳过策略
        self.settle_skip_var.set(bool(data.get("skip_settle", SETTLE_SKIP_DEFAULT)))
        self._set_entry(self.settle_every_entry, data.get("skip_every", SETTLE_EVERY_DEFAULT))
        self._set_entry(self.settle_times_entry, data.get("skip_times", SETTLE_TIMES_DEFAULT))

        # 随机传送 + 走回方案
        self.teleport_var.set(bool(data.get("teleport", TELEPORT_DEFAULT)))
        self.teleport_mode_var.set(data.get("teleport_handle", TELEPORT_HANDLE_DEFAULT))
        self.walk_back_plan_var.set(data.get("walk_back_plan", WALK_BACK_PLAN_DEFAULT))

        # 定时丢卡
        self.discard_var.set(bool(data.get("discard", False)))
        self._set_entry(self.discard_first_entry,
                        data.get("discard_first", DISCARD_FIRST_MINUTES))
        self._set_entry(self.discard_interval_entry,
                        data.get("discard_interval", DISCARD_INTERVAL_MINUTES))

        self._on_settle_skip_change()
        self._on_teleport_change()
        self._on_mode_change()

    # ============ 保存预设 ============

    def _on_save_preset(self):
        """把界面上「开始执行」以上的全部设置存成一组自定义预设。"""
        if not self.inputs_enabled:
            messagebox.showinfo("提示", "脚本运行中不能保存预设，请先停止脚本")
            return
        name = simpledialog.askstring("保存预设", "给这套设置起个名字：", parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showerror("保存失败", "预设名不能为空")
            return
        if name == "自定义":
            messagebox.showerror("保存失败", "「自定义」是预留项，请换个名字")
            return
        if name in presets_lib.BUILTIN_PRESETS:
            messagebox.showerror("保存失败", f"「{name}」是内置预设，不能覆盖，请换个名字")
            return
        data = self._collect_preset_data()
        if data is None:
            return
        try:
            presets_lib.save_user_preset(name, data)
        except OSError as exc:
            messagebox.showerror("保存失败", f"写预设文件失败：{exc}")
            return
        self._refresh_preset_choices(name)
        messagebox.showinfo("已保存", f"预设「{name}」已保存，下次启动也能直接选用")

    def _collect_preset_data(self):
        """把界面上的当前设置打包成一份预设数据（字段与 fight_presets.py 一致）。"""
        names = [slot.get().strip() for slot in self.name_slots if slot.get().strip()]
        center_east = self._read_positive_int(self.east_entry, "中心坐标的东")
        if center_east is None:
            return None
        center_south = self._read_positive_int(self.south_entry, "中心坐标的南")
        if center_south is None:
            return None

        if self.mode_var.get() == core.MODE_ROUTE:
            route = self._read_route_points()
            if route is None:
                return None
        else:
            route = []

        hp_safe = self._read_nonneg_int(self.hp_safe_entry, "安全生命")
        if hp_safe is None:
            return None
        mp_safe = self._read_nonneg_int(self.mp_safe_entry, "安全魔法")
        if mp_safe is None:
            return None
        skip_every = self._read_nonneg_int(self.settle_every_entry, "结算跳过 - 每几次战斗")
        if skip_every is None:
            return None
        skip_times = self._read_nonneg_int(self.settle_times_entry, "结算跳过 - 跳过几次")
        if skip_times is None:
            return None
        discard_first = self._read_nonneg_int(self.discard_first_entry, "丢卡首次时间")
        if discard_first is None:
            return None
        discard_interval = self._read_nonneg_int(self.discard_interval_entry, "丢卡间隔")
        if discard_interval is None:
            return None

        return {
            "preset": self.preset_combo.get(),
            "names": names,
            "mode": self.mode_var.get(),
            "center": (center_east, center_south),
            "range": int(self.range_combo.get()),
            "shake": bool(self.shake_var.get()),
            "shake_range": int(self.shake_range_combo.get() or core.ROUTE_SHAKE_RANGE),
            "route": route,
            "hp_safe": hp_safe,
            "mp_safe": mp_safe,
            "skip_settle": bool(self.settle_skip_var.get()),
            "skip_every": skip_every,
            "skip_times": skip_times,
            "teleport": bool(self.teleport_var.get()),
            "teleport_handle": self.teleport_mode_var.get(),
            "walk_back_plan": self.walk_back_plan_var.get(),
            "discard": bool(self.discard_var.get()),
            "discard_first": discard_first,
            "discard_interval": discard_interval,
        }

    def _read_positive_int(self, entry, field_name):
        """读取正整数输入框；不合法时弹提示并返回 None。"""
        raw = entry.get().strip()
        if not raw.isdigit() or int(raw) <= 0:
            messagebox.showerror("输入错误", f"{field_name} 必须是正整数：{raw or '（为空）'}")
            return None
        return int(raw)

    def _read_nonneg_int(self, entry, field_name):
        """读取非负整数输入框（0 合法）；不合法时弹提示并返回 None。"""
        raw = entry.get().strip()
        if not raw.isdigit():
            messagebox.showerror("输入错误", f"{field_name} 必须是非负整数：{raw or '（为空）'}")
            return None
        return int(raw)

    def _read_route_points(self):
        """读 A~D 四组路线坐标：两格都空跳过；只填一半或非正整数报错；至少两点且不重复。"""
        points = []
        for index, (east_entry, south_entry) in enumerate(self.route_entries):
            tag = "ABCD"[index]
            raw_east = east_entry.get().strip()
            raw_south = south_entry.get().strip()
            if not raw_east and not raw_south:
                continue
            if not raw_east or not raw_south:
                messagebox.showerror("输入错误",
                                     f"路线点 {tag} 的东、南要一起填：当前 东 {raw_east or '（空）'}、"
                                     f"南 {raw_south or '（空）'}")
                return None
            if (not raw_east.isdigit() or int(raw_east) <= 0
                    or not raw_south.isdigit() or int(raw_south) <= 0):
                messagebox.showerror("输入错误",
                                     f"路线点 {tag} 必须填两个正整数：当前 东 {raw_east}、南 {raw_south}")
                return None
            points.append((int(raw_east), int(raw_south)))
        if len(points) < 2:
            messagebox.showerror("输入错误", "路线模式至少需要 2 个坐标点：A、B 都要填")
            return None
        if len(set(points)) != len(points):
            messagebox.showerror("输入错误", "路线点不能重复（同一个坐标填了两次），请改成不同的点")
            return None
        return points

    # ============ 输入联动 ============

    def _on_preset_change(self):
        """切换编队时更新“共 N 个窗口”提示，并只启用编队需要的角色槽位。"""
        preset = self.preset_combo.get()
        sizes = runner.preset_sizes(preset)
        if sizes is None:
            sizes = (2, 2)
        self.sizes = sizes
        need = runner.total_windows(sizes)
        teams = len(sizes)
        self.need_var.set(f"共 {need} 个窗口 / {teams} 支队伍")
        for index, combo in enumerate(self.name_slots):
            state = "normal" if (self.inputs_enabled and index < need) else "disabled"
            combo.config(state=state)

    def _on_mode_change(self):
        """切换走动模式时禁用当前模式用不到的输入。"""
        if not self.inputs_enabled:
            return
        center_mode = self.mode_var.get() == core.MODE_CENTER
        for entry in (self.east_entry, self.south_entry):
            entry.config(state="normal" if center_mode else "disabled")
        self.range_combo.config(state="readonly" if center_mode else "disabled")
        route_state = "disabled" if center_mode else "normal"
        for east_entry, south_entry in self.route_entries:
            east_entry.config(state=route_state)
            south_entry.config(state=route_state)
        # 抖动只对路线模式有意义：中心点模式下开关和数值都灰掉
        self.shake_check.config(state="disabled" if center_mode else "normal")
        self._on_shake_change()

    def _on_shake_change(self):
        """只有「路线模式 + 勾选路线抖动」时才允许选抖动数值。"""
        usable = (self.inputs_enabled and self.mode_var.get() == core.MODE_ROUTE
                  and bool(self.shake_var.get()))
        self.shake_range_combo.config(state="readonly" if usable else "disabled")

    def _set_party_text(self, lines):
        """按 MAX_SLOTS 行显示队伍状态（不足补空行），窗口高度不随队伍数量跳动。"""
        rows = list(lines)[:MAX_SLOTS]
        rows += [""] * (MAX_SLOTS - len(rows))
        self.party_var.set("\n".join(rows))

    def _set_inputs_enabled(self, enabled):
        """运行期间锁住所有输入；放开时按当前编队与走动模式重新计算可用状态。"""
        self.inputs_enabled = enabled
        self.chooser_combo.config(state="readonly" if enabled else "disabled")
        self.save_preset_btn.config(state="normal" if enabled else "disabled")
        self.preset_combo.config(state="readonly" if enabled else "disabled")
        self.range_combo.config(state="readonly" if enabled else "disabled")
        for entry in (self.east_entry, self.south_entry, self.hp_safe_entry, self.mp_safe_entry,
                      self.discard_first_entry, self.discard_interval_entry,
                      *[e for pair in self.route_entries for e in pair]):
            entry.config(state="normal" if enabled else "disabled")
        for combo in self.name_slots:
            combo.config(state="normal" if enabled else "disabled")
        self.discard_check.config(state="normal" if enabled else "disabled")
        self.settle_skip_check.config(state="normal" if enabled else "disabled")
        self.teleport_check.config(state="normal" if enabled else "disabled")
        if not enabled:
            self.shake_check.config(state="disabled")
            self.shake_range_combo.config(state="disabled")
        if enabled:
            self._on_preset_change()
            self._on_mode_change()
            self._on_settle_skip_change()
            self._on_teleport_change()
        else:
            self.settle_every_entry.config(state="disabled")
            self.settle_times_entry.config(state="disabled")
            self.teleport_auto_radio.config(state="disabled")
            self.teleport_manual_radio.config(state="disabled")
            self.walk_back_plan_combo.config(state="disabled")

    # ============ 按钮动作 ============

    def on_start_or_pause(self):
        """主按钮：空闲时开始，运行中暂停，已暂停时继续。"""
        if self.state == "idle":
            self._start()
        elif self.state == "running":
            self._pause()
        elif self.state == "paused":
            self._resume()

    def _collect_names(self):
        """按当前编队取角色名；为空/重复时弹提示并返回 None。"""
        need = runner.total_windows(self.sizes)
        names = []
        for combo in self.name_slots[:need]:
            raw = combo.get().strip()
            if not raw:
                messagebox.showerror("输入错误", f"编队需要 {need} 个角色名，请把前 {need} 个都填上")
                return None
            names.append(raw)
        if len(set(names)) != len(names):
            messagebox.showerror("输入错误", "角色名不能重复（同一个窗口不能同时当两个角色）")
            return None
        return names

    def _start(self):
        mode = self.mode_var.get()
        names = self._collect_names()
        if names is None:
            return

        center = None
        move_range = None
        route_points = None
        if mode == core.MODE_CENTER:
            east = self._read_positive_int(self.east_entry, "中心坐标 东")
            if east is None:
                return
            south = self._read_positive_int(self.south_entry, "中心坐标 南")
            if south is None:
                return
            center = (east, south)
            move_range = int(self.range_combo.get() or core.RANDOM_MOVE_SIZE)
        else:
            route_points = self._read_route_points()
            if route_points is None:
                return

        hp_safe = self._read_nonneg_int(self.hp_safe_entry, "生命安全值")
        if hp_safe is None:
            return
        mp_safe = self._read_nonneg_int(self.mp_safe_entry, "魔法安全值")
        if mp_safe is None:
            return

        # 定时丢卡节奏：只有勾选时校验输入框，不勾选时用默认值占位
        if self.discard_var.get():
            first_minutes = self._read_positive_int(self.discard_first_entry, "首次丢卡时间（分钟）")
            if first_minutes is None:
                return
            interval_minutes = self._read_positive_int(self.discard_interval_entry, "丢卡间隔（分钟）")
            if interval_minutes is None:
                return
        else:
            first_minutes = DISCARD_FIRST_MINUTES
            interval_minutes = DISCARD_INTERVAL_MINUTES
        discard_first_seconds = first_minutes * 60
        discard_interval_seconds = interval_minutes * 60

        # 结算跳过策略：勾选时校验两个次数；不勾选则一律等结算自动消失
        skip_settle = bool(self.settle_skip_var.get())
        if skip_settle:
            skip_every = self._read_positive_int(self.settle_every_entry, "每几次战斗跳过（次数）")
            if skip_every is None:
                return
            skip_times = self._read_nonneg_int(self.settle_times_entry, "每轮跳过次数")
            if skip_times is None:
                return
            if skip_times > skip_every:
                messagebox.showerror(
                    "启动失败",
                    f"每轮跳过的次数（{skip_times}）不能大于每轮战斗次数（{skip_every}）")
                return
        else:
            skip_every = core.SETTLE_SKIP_EVERY
            skip_times = 0

        # 随机传送：没勾选就完全不判跳变（挂机点没有传送时不会被误判）
        teleport_enabled = bool(self.teleport_var.get())
        teleport_handle = (self.teleport_mode_var.get() if teleport_enabled
                           else core.TELEPORT_AUTO)
        walk_back_plan = (self.walk_back_plan_var.get() if teleport_enabled
                          else WALK_BACK_PLAN_DEFAULT)

        shake = bool(self.shake_var.get()) and mode == core.MODE_ROUTE
        shake_range = (int(self.shake_range_combo.get() or core.ROUTE_SHAKE_RANGE)
                       if shake else core.ROUTE_SHAKE_RANGE)

        try:
            core.configure(center=center, move_range=move_range,
                           hp_safe=hp_safe, mp_safe=mp_safe,
                           mode=mode, route_points=route_points,
                           skip_settle=skip_settle, skip_every=skip_every,
                           skip_times=skip_times, teleport=teleport_enabled,
                           teleport_handle=teleport_handle,
                           walk_back_plan=walk_back_plan,
                           shake=shake, shake_range=shake_range)
            manager = runner.FightManager.from_names(names, self.sizes)
        except (ValueError, core.SetupError) as exc:
            messagebox.showerror("启动失败", str(exc))
            return

        self.manager = manager
        self.hpmp_snapshot = {}
        self.enable_discard = bool(self.discard_var.get())
        self.discard_first_seconds = discard_first_seconds
        self.discard_interval_seconds = discard_interval_seconds
        core.reset_current_stage()
        self.completed = False
        self.fail_reason = None
        self.elapsed_base = 0.0
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set("运行中")
        self.start_btn.config(text="暂停", state="normal")
        self.stop_btn.config(state="normal")
        self._set_inputs_enabled(False)
        self._set_party_text(self._plan_lines())

        self.worker = threading.Thread(target=self._worker_main, args=(manager,), daemon=True)
        self.worker.start()

    def _plan_lines(self):
        """空闲/启动时按当前编队显示分组预览。"""
        need = runner.total_windows(self.sizes)
        names = []
        for combo in self.name_slots[:need]:
            names.append(combo.get().strip() or "（未填）")
        lines = []
        start = 0
        for index, size in enumerate(self.sizes):
            members = names[start:start + size]
            start += size
            label = f"{runner.TEAM_LABELS[index]}组" if len(self.sizes) > 1 else "队伍"
            lines.append(f"{label}（{'、'.join(members)}）：未开始")
        return lines

    def _pause(self, reason=""):
        """暂停全部组（reason 非空表示自动暂停的原因）。"""
        if self.manager is not None:
            self.manager.pause()
        self._freeze_timer()
        self.state = "paused"
        self.state_var.set("暂停中")
        self.start_btn.config(text="继续")

    def _resume(self):
        """继续全部组（同时清掉自动暂停的原因）。"""
        if self.manager is not None:
            self.manager.resume()
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set("运行中")
        self.start_btn.config(text="暂停")

    def _stop(self):
        """停止全部组，等后台线程收尾后界面复位。"""
        if self.manager is not None:
            self.manager.stop()
        self._freeze_timer()
        self.state = "stopping"
        self.state_var.set("停止中")
        self.start_btn.config(text="开始执行", state="disabled")
        self.stop_btn.config(state="disabled")

    def _freeze_timer(self):
        """把当前运行段落的时间结算进 elapsed_base，并暂停计时。"""
        if self.run_start is not None:
            self.elapsed_base += time.time() - self.run_start
            self.run_start = None

    def shutdown(self):
        """关闭窗口前调用：停止后台线程、取消息刷新任务并结束监控。"""
        if self.manager is not None:
            self.manager.stop()
        if self._refresh_job is not None:
            try:
                self.root.after_cancel(self._refresh_job)
            except Exception:
                pass
            self._refresh_job = None
        if self._log_job is not None:
            try:
                self.root.after_cancel(self._log_job)
            except Exception:
                pass
            self._log_job = None
        self._hpmp_stop.set()

    # ============ 后台线程 ============

    def _worker_main(self, manager):
        """后台线程：查窗口 -> 逐组准备（队长开小地图/读坐标）-> 启动各组挂机 -> 等停止。"""
        try:
            missing = manager.find_windows()
            if missing:
                self.fail_reason = f"找不到这些角色的窗口：{'、'.join(missing)}"
                return
            manager.prepare()
        except core.SetupError as exc:
            self.fail_reason = str(exc)
            return
        except Exception as exc:
            self.fail_reason = f"启动准备失败：{exc}"
            return

        try:
            manager.start(enable_discard=getattr(self, "enable_discard", False),
                          discard_first=self.discard_first_seconds,
                          discard_interval=self.discard_interval_seconds)
            while manager.alive_parties():
                time.sleep(0.5)
        except Exception as exc:
            self.fail_reason = f"挂机循环异常退出：{exc}"
        finally:
            manager.stop()
            manager.wait(timeout=5)
            self.completed = True

    # ============ 血魔监控 ============

    def _hpmp_loop(self):
        """后台读各窗口血魔（只截屏，不动鼠标键盘）。"""
        while not self._hpmp_stop.is_set():
            try:
                manager = self.manager
                if manager is not None:
                    snapshot = {}
                    for party in manager.parties:
                        stage = None if party.stage == core.STAGE_UNKNOWN else party.stage
                        for name, hwnd in party.members():
                            if hwnd is None:
                                continue
                            snapshot[(party.label, name)] = core.read_hp_mp(hwnd, stage)
                    self.hpmp_snapshot = snapshot
            except Exception:
                pass
            self._hpmp_stop.wait(HPMP_READ_INTERVAL)

    def _party_status_line(self, party):
        """一行的队伍状态：组名（成员）：阶段 · 本队战斗次数。"""
        if party.last_error:
            state = party.last_error
        elif party.pause_event.is_set():
            state = f"已暂停（{party.pause_reason}）" if party.pause_reason else "已暂停"
        elif party.is_alive():
            state = core.get_stage_label(party.stage)
        else:
            state = "已停止"
        return f"{party.describe()}：{state} · {party.battle_count} 战"

    # ============ 状态刷新 ============

    def refresh_stats(self):
        """界面线程每秒刷新一次：计时、战斗次数、状态、队伍状态、血魔表。"""
        if self.fail_reason:
            reason = self.fail_reason
            self.fail_reason = None
            messagebox.showerror("运行失败", reason)
            self.manager = None
            if self.state in ("running", "paused", "stopping"):
                self.state = "idle"
                self.state_var.set("未开始")
                self.start_btn.config(text="开始执行", state="normal")
                self.stop_btn.config(state="disabled")
                self._set_inputs_enabled(True)
                self._clear_party_coords()

        elapsed = self.elapsed_base
        if self.run_start is not None:
            elapsed += time.time() - self.run_start
        self.time_var.set(format_duration(elapsed))

        manager = self.manager
        if manager is not None:
            self.battle_var.set(f"{manager.total_battles()}次")

        if self.state == "stopping" and self.completed:
            self.manager = None
            self.state = "idle"
            self.state_var.set("已停止")
            self.start_btn.config(text="开始执行", state="normal")
            self.stop_btn.config(state="disabled")
            self._set_inputs_enabled(True)
            self._set_party_text(self._plan_lines())
            self._fill_hpmp_table([])
            self._clear_party_coords()
            self.discard_status_var.set("已停止")
        elif self.state == "running" and self.completed:
            self.manager = None
            self.state = "idle"
            self.state_var.set("已停止")
            self.start_btn.config(text="开始执行", state="normal")
            self.stop_btn.config(state="disabled")
            self._set_inputs_enabled(True)
            self._set_party_text(self._plan_lines())
            self._fill_hpmp_table([])
            self._clear_party_coords()
            self.discard_status_var.set("已停止")
        elif manager is not None and self.state in ("running", "paused", "stopping"):
            self._set_party_text(self._party_status_line(party) for party in manager.parties)
            self._fill_hpmp_table(manager.windows())
            self._refresh_party_coords(manager)
            self.discard_status_var.set(
                manager.discard_status if manager.discard_enabled else "未启用")

        self._refresh_job = self.root.after(STATUS_REFRESH_MS, self.refresh_stats)

    def _fill_hpmp_table(self, rows):
        """把血魔快照填进固定 6 行表格；没有对应行时清空。"""
        for index, (name_lbl, hp_lbl, mp_lbl) in enumerate(self.hpmp_cells):
            if index >= len(rows):
                name_lbl.config(text="")
                hp_lbl.config(text="")
                mp_lbl.config(text="")
                continue
            party_label, name, _hwnd = rows[index]
            name_lbl.config(text=f"{party_label}·{name}")
            values = self.hpmp_snapshot.get((party_label, name))
            if values is None:
                hp_lbl.config(text="--")
                mp_lbl.config(text="--")
                continue
            cur_hp, max_hp, cur_mp, max_mp = values
            hp_lbl.config(text=f"{cur_hp}/{max_hp}" if max_hp else "--")
            mp_lbl.config(text=f"{cur_mp}/{max_mp}" if max_mp else "--")

    def _party_target(self, party):
        """本组当前的目标坐标：路线模式是本组正在走的路线点，中心点模式是中心点。"""
        if core.WALK_MODE == core.MODE_ROUTE and core.ROUTE_POINTS:
            return core.ROUTE_POINTS[party.route_index % len(core.ROUTE_POINTS)]
        return core.CENTER_POSITION

    def _clear_party_coords(self):
        """清空所有队伍的坐标行（停止/空闲时用）。"""
        self.coord_cache = {}
        for var in self.coord_vars:
            var.set("")

    def _refresh_party_coords(self, manager):
        """每个队伍一行：队长当前坐标 + 目标坐标；战斗/结算画面没有坐标 HUD，不读取。"""
        parties = list(manager.parties) if manager is not None else []
        for index, var in enumerate(self.coord_vars):
            if index >= len(parties):
                var.set("")
                continue
            party = parties[index]
            target = self._party_target(party)
            loc = None
            if party.leader_hwnd is not None:
                if party.stage not in (core.STAGE_BATTLE, core.STAGE_SETTLEMENT,
                                       core.STAGE_UNKNOWN):
                    loc = core.get_location(party.leader_hwnd)
                    if loc is not None:
                        self.coord_cache[party.label] = loc
                else:
                    loc = self.coord_cache.get(party.label)   # 保持上次显示
            cur = f"东 {loc[0]} 南 {loc[1]}" if loc else "东 --  南 --"
            var.set(f"{party.label}：当前 {cur}  → 目标 东 {target[0]} 南 {target[1]}")


def main():
    """启动界面。"""
    root = tk.Tk()
    app = FightAnywhereApp(root)

    def on_close():
        app.shutdown()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
