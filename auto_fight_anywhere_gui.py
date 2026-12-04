"""auto_fight_anywhere 的启动界面：选编队、填角色名、选走动模式、开始/暂停/继续/停止。

界面结构（用标签页分页，开始执行/停止按钮固定在标签页之外的底部）：
    第 1 页「预设与编队」：选择预设（内置「坎村1」/「自定义」，选预设会填好三页里的全部设置）、
                          编队方式（5人1队 / 2人1队×2队 / 2人1队×3队 / 3人1队×2队 / 每人1队×5队 / 每人1队×6队）、
                          角色名（最多 6 个槽位，按所选编队的窗口数启用，顺序即分组成员顺序）
    第 2 页「走动设置」：走动模式（中心点模式 / 路线模式）、行走范围（1~10）、
                        中心坐标（东、南）、路线坐标（A~D，路线模式下按 A→B→C→D→A 循环）
    第 3 页「安全与定时」：安全血魔（生命安全值 / 最低魔法 / 补魔魔法；低于最低魔法时，
                          勾了自动料理就从指定背包吃料理、把低于补魔魔法的人全补一遍，没勾就暂停该队；
                          0 表示不检查）、
                          重新定位（不重新定位 / 每 1~10 次战斗读一次真实坐标；按次数定位时那一场
                                    按设置等结算画面消失 / 点一次窗口中央跳过；旁边是端点容差 1~3 格）、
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
import hotkey_watcher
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
DISCARD_MODE_TIMER = card_dropper.DISCARD_MODE_TIMER
DISCARD_MODE_BATTLES = card_dropper.DISCARD_MODE_BATTLES
DISCARD_BATTLES_DEFAULT = card_dropper.DROP_BATTLE_INTERVAL
# 自动叠碎片的默认场次：0 表示不自动叠碎片（不用叠就不动它）
STACK_EVERY_DEFAULT = core.STACK_EVERY

# 预设下拉：内置预设 + 用户保存的预设 + 自定义（自定义表示手动填下面各项，不覆盖当前输入）
PRESET_CHOICES = presets_lib.preset_names() + ("自定义",)
# 默认选中的预设（名字不存在时退回第一个可用预设，避免启动时下拉显示一个不存在的名字）
DEFAULT_PRESET_NAME = "海底一楼"


def default_preset_name() -> str:
    """当前可用的默认预设：优先 DEFAULT_PRESET_NAME，不存在就用第一个内置预设。"""
    names = presets_lib.preset_names()
    if DEFAULT_PRESET_NAME in names:
        return DEFAULT_PRESET_NAME
    return names[0] if names else "自定义"
# 重新定位的默认策略：每 10 次战斗定位一次，方式为等待结算画面消失
LOCATE_EVERY_DEFAULT = core.LOCATE_EVERY
# 下拉选项：第一项「不重新定位」（对应 0），后面是 1~10 次
LOCATE_EVERY_NEVER = "不重新定位"
LOCATE_EVERY_OPTIONS = (LOCATE_EVERY_NEVER,) + tuple(
    str(value) for value in range(max(1, core.LOCATE_EVERY_MIN), core.LOCATE_EVERY_MAX + 1))
LOCATE_MODE_DEFAULT = core.LOCATE_MODE
# 端点容差下拉（格）：推算坐标落在端点这个范围内就算到点
ROUTE_TOLERANCE_DEFAULT = core.ROUTE_REACH_TOLERANCE
ROUTE_TOLERANCE_OPTIONS = tuple(str(value) for value in range(core.ROUTE_TOLERANCE_MIN,
                                                             core.ROUTE_TOLERANCE_MAX + 1))
# 中心点模式：连续几次走位都没进战斗就强制定位并回中心点（1~5）
CENTER_MISS_DEFAULT = core.CENTER_MISS_LIMIT
CENTER_MISS_OPTIONS = tuple(str(value) for value in range(core.CENTER_MISS_MIN,
                                                          core.CENTER_MISS_MAX + 1))


def locate_every_value(text, fallback=None) -> int:
    """把下拉里的文字转成间隔数字：「不重新定位」= 0，其余按整数，非法值用 fallback。"""
    text = str(text or "").strip()
    if text == LOCATE_EVERY_NEVER:
        return 0
    try:
        return int(text)
    except (TypeError, ValueError):
        return LOCATE_EVERY_DEFAULT if fallback is None else fallback


def locate_every_text(value) -> str:
    """把间隔数字转成下拉里显示的文字：0 显示「不重新定位」。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = LOCATE_EVERY_DEFAULT
    return LOCATE_EVERY_NEVER if value <= 0 else str(value)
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
# 角色血魔表读取周期（秒）：只影响界面显示，不参与挂机判定；
# 每次要截 6 个窗口的 HUD，拉长到 3 秒可以把界面这块的截图开销降到原来的三分之二
HPMP_READ_INTERVAL = 3.0
# 血魔表配色：生命绿色、魔法蓝色
HP_COLOR = "#0a7d32"
MP_COLOR = "#1f5fd0"
# 运行日志页：多久把队列里的日志搬进文本框一次（毫秒），最多保留多少行
LOG_POLL_MS = 200
LOG_MAX_LINES = 2000
# 全局暂停快捷键轮询周期（毫秒）：钩子线程只往队列里塞一个标记，界面线程来这里取
HOTKEY_POLL_MS = 100
# 窗口固定大小（用户要求）：和游戏客户端一样的 640x480，说明文字改成 tooltip 才塞得下
WINDOW_WIDTH = 640
WINDOW_HEIGHT = 480
# tooltip：鼠标停多久弹出来、文字最宽多少像素、底色与字号
TOOLTIP_DELAY_MS = 400
TOOLTIP_WRAP = 320
TOOLTIP_BG = "#ffffe1"
TOOLTIP_FONT = ("Microsoft YaHei UI", 9)
# 全局暂停/继续/开始快捷键（Ctrl+C 改成了 Ctrl+Z：Ctrl+C 太容易和游戏/其它程序的复制撞）
HOTKEY_TEXT = "Ctrl+Z"
# 未开始/运行中/暂停中三个状态的主按钮文案都顺带提示同一个快捷键
BTN_START = f"开始执行 ({HOTKEY_TEXT})"
BTN_PAUSE = f"暂停 ({HOTKEY_TEXT})"
BTN_RESUME = f"继续 ({HOTKEY_TEXT})"


def start_btn_texts():
    """主按钮会用到的全部文案（固定窗口宽度时按其中最宽的一版量）。"""
    return (BTN_START, BTN_PAUSE, BTN_RESUME)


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


class _Tooltip:
    """悬停提示：鼠标在控件上停一会儿就在它下面弹出说明，移开就收掉。

    界面固定 640x480，说明文字不再直接摆在表里（那会把窗口撑宽），
    统一挂到对应控件的 tooltip 上，想看细节把鼠标停上去就行。
    """

    def __init__(self, widget, text, delay=None):
        self.widget = widget
        self.text = text
        self.delay = TOOLTIP_DELAY_MS if delay is None else int(delay)
        self._job = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")

    def set_text(self, text):
        """换一句说明（有的说明随下拉取值变）。"""
        self.text = text
        if self._tip is not None:
            self.hide()

    def _schedule(self, _event=None):
        self._cancel()
        self._job = self.widget.after(self.delay, self.show)

    def _cancel(self):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except Exception:          # 控件已经销毁
                pass
            self._job = None

    def show(self):
        self._job = None
        if self._tip is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 10
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        except tk.TclError:
            return
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.wm_geometry(f"+{x}+{y}")
        # 主窗口若设过 topmost，提示框不加这一句会被压在下面看不见
        try:
            tip.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(tip, text=self.text, justify="left", background=TOOLTIP_BG,
                 relief="solid", borderwidth=1, wraplength=TOOLTIP_WRAP,
                 font=TOOLTIP_FONT).pack(ipadx=6, ipady=3)
        self._tip = tip

    def hide(self, _event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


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
        self.enable_discard = False       # 本轮是否启用丢卡（点开始执行时按勾选状态记录）
        self.discard_first_seconds = DISCARD_FIRST_MINUTES * 60
        self.discard_interval_seconds = DISCARD_INTERVAL_MINUTES * 60
        self.discard_mode = DISCARD_MODE_TIMER
        self.discard_battles = DISCARD_BATTLES_DEFAULT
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
        ttk.Label(status_frame, textvariable=self.discard_status_var, width=28, anchor="w",
                  padding=(0, 3)).pack(side="left")

        # ---- 角色血魔表与队伍状态在「运行状态」页创建（见下方 page4）----

        # 血魔数据：{(组标识, 角色名): (当前生命, 最大生命, 当前魔法, 最大魔法)}
        self.hpmp_snapshot = {}
        self._hpmp_stop = threading.Event()
        self._hpmp_thread = threading.Thread(target=self._hpmp_loop, daemon=True)
        self._hpmp_thread.start()

        # ---- 底部按钮（在标签页之外）----
        button_frame = ttk.Frame(root, padding=(10, 6, 10, 4))
        button_frame.pack(side="bottom", fill="x")
        button_frame.columnconfigure(0, weight=1)
        self.start_btn = ttk.Button(button_frame, text=BTN_START, command=self.on_start_or_pause)
        self.start_btn.grid(row=0, column=0, sticky="ew")
        self.stop_btn = ttk.Button(button_frame, text="停止", width=8, command=self._stop,
                                   state="disabled")
        self.stop_btn.grid(row=0, column=1, sticky="e", padx=(8, 0))

        # ---- 标签页：设置放前三页，运行状态与日志各占一页 ----
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=6, pady=(8, 4))

        # ---- 第一页：选择预设 / 编队方式 / 角色名 ----
        form = ttk.Frame(self.notebook, padding=10)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="预设与编队")

        # 第 1 行：选择预设（内置「坎村默认」一键填表，或自定义手填）
        ttk.Label(form, text="选择预设：").grid(row=0, column=0, sticky="w", pady=4)
        chooser_frame = ttk.Frame(form)
        chooser_frame.grid(row=0, column=1, sticky="w", pady=4)
        self.chooser_combo = ttk.Combobox(chooser_frame, width=12, values=PRESET_CHOICES,
                                          state="readonly")
        self.chooser_combo.set(default_preset_name())
        self.chooser_combo.pack(side="left")
        self.chooser_combo.bind("<<ComboboxSelected>>",
                                lambda _event: self._on_chooser_change())
        self.save_preset_btn = ttk.Button(chooser_frame, text="保存为预设…",
                                          command=self._on_save_preset)
        self.save_preset_btn.pack(side="left", padx=(10, 0))
        self.delete_preset_btn = ttk.Button(chooser_frame, text="删除该预设",
                                            command=self._on_delete_preset)
        self.delete_preset_btn.pack(side="left", padx=(6, 0))
        self._add_tip(self.chooser_combo,
                      "选一个预设会一次性把三页里的设置全部填好。\n"
                      "「保存为预设」把当前三页的设置存成新预设（同名覆盖）；\n"
                      "「删除该预设」只删自己存的预设，内置预设删不掉。")

        # 第 1 行：编队方式
        self.form_label_preset = ttk.Label(form, text="编队方式：")
        self.form_label_preset.grid(row=1, column=0, sticky="w", pady=4)
        preset_frame = ttk.Frame(form)
        preset_frame.grid(row=1, column=1, sticky="w", pady=4)
        self.preset_combo = ttk.Combobox(preset_frame, width=24, values=PRESET_OPTIONS,
                                         state="readonly")
        self.preset_combo.set(PRESET_OPTIONS[0])
        self.preset_combo.pack(side="left")
        self.preset_combo.bind("<<ComboboxSelected>>", lambda _event: self._on_preset_change())
        self._add_tip(self.preset_combo,
                      "决定开几个游戏窗口、分成几组：\n"
                      "· 5人组1队（5窗口）：5 个窗口同一队\n"
                      "· 5人组2队（5窗口）：两队，一队 3 人一队 2 人\n"
                      "· 4人组X队 等：按人数拆组，最多 6 个窗口")
        self.need_var = tk.StringVar(value="")
        ttk.Label(preset_frame, textvariable=self.need_var, foreground="#666666").pack(
            side="left", padx=(10, 0))

        # 第 2 行：角色名（6 个槽位，两行三列）
        self.form_label_names = ttk.Label(form, text="角色名：")
        self.form_label_names.grid(row=2, column=0, sticky="w", pady=4)
        self._add_tip(self.form_label_names,
                      "顺序就是分组成员顺序：每队第一个是队长。\n"
                      "下拉里只列当前已打开的游戏窗口角色名；没开窗的角色可以先留着「角色一~角色六」占位。")
        names_frame = ttk.Frame(form)
        names_frame.grid(row=2, column=1, sticky="w", pady=4)
        self.name_slots = []
        detected = discover_names()
        # 默认占位名：预设「海底一楼」里用的就是「角色一~角色六」
        fallback_names = [f"角色{cn}" for cn in "一二三四五六"]
        choices = list(detected)          # 下拉只列当前已打开的游戏窗口角色名
        for index in range(MAX_SLOTS):
            row, col = divmod(index, 3)
            cell = ttk.Frame(names_frame)
            cell.grid(row=row, column=col, sticky="w", padx=(0, 10), pady=(0, 3))
            ttk.Label(cell, text=f"{index + 1}.").pack(side="left")
            combo = ttk.Combobox(cell, width=9, values=choices)
            combo.pack(side="left")
            combo.set(fallback_names[index])
            self.name_slots.append(combo)

        # ---- 第二页：走动模式 / 行走范围 / 中心坐标 / 路线坐标 ----
        form = ttk.Frame(self.notebook, padding=10)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="走动设置")

        # 第 1 行：中心点模式 + 中心坐标 + 行走范围
        ttk.Label(form, text="").grid(row=0, column=0, sticky="w", pady=4)
        center_frame = ttk.Frame(form)
        center_frame.grid(row=0, column=1, sticky="w", pady=4)
        self.mode_var = tk.StringVar(value=core.MODE_CENTER)
        center_radio = ttk.Radiobutton(center_frame, text="中心点模式", value=core.MODE_CENTER,
                                       variable=self.mode_var, command=self._on_mode_change)
        center_radio.pack(side="left")
        self._add_tip(center_radio,
                      "在中心坐标 ±行走范围 的方形区域里随机走动遇敌；\n"
                      "连续几次走位都没进战斗就强制定位、走回中心点再来。")
        ttk.Separator(center_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        digits_only = (self.root.register(self._validate_digits), "%P")
        ttk.Label(center_frame, text="中心 东").pack(side="left")
        self.east_entry = ttk.Entry(center_frame, width=4, validate="key",
                                    validatecommand=digits_only)
        self.east_entry.insert(0, str(core.CENTER_POSITION[0]))
        self.east_entry.pack(side="left", padx=(4, 8))
        ttk.Label(center_frame, text="南").pack(side="left")
        self.south_entry = ttk.Entry(center_frame, width=4, validate="key",
                                     validatecommand=digits_only)
        self.south_entry.insert(0, str(core.CENTER_POSITION[1]))
        self.south_entry.pack(side="left", padx=(4, 8))
        ttk.Separator(center_frame, orient="vertical").pack(side="left", fill="y", padx=8)
        range_label = ttk.Label(center_frame, text="范围")
        range_label.pack(side="left")
        self.range_combo = ttk.Combobox(center_frame, width=4, values=RANGE_OPTIONS,
                                        state="readonly")
        self.range_combo.set(str(core.RANDOM_MOVE_SIZE))
        self.range_combo.pack(side="left", padx=(4, 0))
        self._add_tip(range_label, "中心点模式下允许离中心点多远（格）；越大走动范围越宽。")

        # 第 2 行：路线模式 + 路线抖动 + 抖动数值（勾上抖动才把每趟直线的点逐个随机偏移）
        ttk.Label(form, text="").grid(row=1, column=0, sticky="w", pady=4)
        route_mode_frame = ttk.Frame(form)
        route_mode_frame.grid(row=1, column=1, sticky="w", pady=4)
        route_radio = ttk.Radiobutton(route_mode_frame, text="路线模式", value=core.MODE_ROUTE,
                                      variable=self.mode_var, command=self._on_mode_change)
        route_radio.pack(side="left")
        self._add_tip(route_radio,
                      "在下面 A→B→C→D→A 之间来回走，走到端点强制校准坐标。\n"
                      "路线点只填两三个也行，剩下的留空。")
        ttk.Separator(route_mode_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        self.shake_var = tk.BooleanVar(value=core.ROUTE_SHAKE_ENABLED)
        self.shake_check = ttk.Checkbutton(route_mode_frame, text="路线抖动",
                                           variable=self.shake_var,
                                           command=self._on_shake_change)
        self.shake_check.pack(side="left")
        self._add_tip(self.shake_check,
                      "路线模式下把每趟直线上的坐标点随机偏 ±抖动数值 格，看起来更像人手走。")
        ttk.Label(route_mode_frame, text="抖动").pack(side="left", padx=(8, 0))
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

        # 第 4 行：重新定位（不重新定位 / 每 1~10 次）+ 端点容差（1~3 格）
        # 这两项直接作用于「怎么在路线点之间走」，跟着路线坐标一起放，方便对着路线调
        locate_label = ttk.Label(form, text="重新定位：")
        locate_label.grid(row=3, column=0, sticky="w", pady=4)
        locate_frame = ttk.Frame(form)
        locate_frame.grid(row=3, column=1, sticky="w", pady=4)
        self.locate_every_var = tk.StringVar(value=locate_every_text(LOCATE_EVERY_DEFAULT))
        self.locate_every_combo = ttk.Combobox(locate_frame, textvariable=self.locate_every_var,
                                               values=LOCATE_EVERY_OPTIONS,
                                               state="readonly", width=10)
        self.locate_every_combo.pack(side="left", padx=(4, 2))
        self.locate_every_unit = ttk.Label(locate_frame, text="次战斗定位一次")
        self.locate_every_unit.pack(side="left")
        ttk.Label(locate_frame, text="容差").pack(side="left", padx=(14, 0))
        self.route_tolerance_var = tk.StringVar(value=str(ROUTE_TOLERANCE_DEFAULT))
        self.route_tolerance_combo = ttk.Combobox(locate_frame,
                                                  textvariable=self.route_tolerance_var,
                                                  values=ROUTE_TOLERANCE_OPTIONS,
                                                  state="readonly", width=3)
        self.route_tolerance_combo.pack(side="left", padx=(4, 2))
        ttk.Label(locate_frame, text="格算到点").pack(side="left")
        self._add_tip(locate_label,
                      "「每 N 次战斗定位一次」：打完 N 场回等待画面读一次真实坐标纠正推算；\n"
                      "选「不按次数定位」时只在路线端点/连续无战斗时强制定位。\n"
                      "「容差」：离路线点几格以内就算到了。")
        self.locate_tip = self._add_tip(self.locate_every_combo, "")

        # 第 5 行：连续没进战斗的容忍次数（中心点模式：一直不遇敌就强制定位回中心）
        ttk.Label(form, text="连续无战斗：").grid(row=4, column=0, sticky="w", pady=4)
        miss_frame = ttk.Frame(form)
        miss_frame.grid(row=4, column=1, sticky="w", pady=4)
        self.center_miss_var = tk.StringVar(value=str(CENTER_MISS_DEFAULT))
        self.center_miss_combo = ttk.Combobox(miss_frame, textvariable=self.center_miss_var,
                                              values=CENTER_MISS_OPTIONS,
                                              state="readonly", width=3)
        self.center_miss_combo.pack(side="left", padx=(4, 2))
        ttk.Label(miss_frame, text="次走位没进战斗就回中心").pack(side="left")
        self._add_tip(self.center_miss_combo,
                      "中心点模式：连续这么多次走位都没进战斗，就当位置推歪了——"
                      "强制定位一次并走回中心点再来。")

        # 第 6 行：定位那一场怎么回等待画面（不重新定位时这两项置灰）
        ttk.Label(form, text="定位那场：").grid(row=5, column=0, sticky="w", pady=4)
        locate_mode_frame = ttk.Frame(form)
        locate_mode_frame.grid(row=5, column=1, sticky="w", pady=4)
        self.locate_mode_var = tk.StringVar(value=LOCATE_MODE_DEFAULT)
        self.locate_wait_radio = ttk.Radiobutton(locate_mode_frame, text="等结算自己消失",
                                                 value=core.LOCATE_MODE_WAIT,
                                                 variable=self.locate_mode_var)
        self.locate_wait_radio.pack(side="left", padx=(4, 0))
        self._add_tip(self.locate_wait_radio,
                      "定位那一场打完，等结算画面自己散干净再读坐标（稳，推荐）。")
        self.locate_click_radio = ttk.Radiobutton(locate_mode_frame, text="点中央跳过",
                                                  value=core.LOCATE_MODE_CLICK,
                                                  variable=self.locate_mode_var)
        self.locate_click_radio.pack(side="left", padx=(8, 0))
        self._add_tip(self.locate_click_radio,
                      "点一次窗口中央把结算跳过去再读坐标（快）。\n"
                      "点中央有掉线风险，一般还是选「等结算自己消失」。")
        self.locate_every_combo.bind("<<ComboboxSelected>>", self._on_locate_change)

        # ---- 第三页：安全血魔 / 自动料理血瓶 / 随机传送 / 丢卡 ----
        form = ttk.Frame(self.notebook, padding=10)
        form.columnconfigure(1, weight=1)
        self.notebook.add(form, text="安全与定时")

        # 料理/血瓶放在谁包里：候选就是当前已打开窗口的角色名
        self.holder_choices = self._window_name_choices()

        # 第 1 行：安全血魔（生命安全值 / 最低魔法 / 补魔魔法）
        safe_label = ttk.Label(form, text="安全血魔：")
        safe_label.grid(row=0, column=0, sticky="w", pady=4)
        safe_frame = ttk.Frame(form)
        safe_frame.grid(row=0, column=1, sticky="w", pady=4)
        safe_digits = (self.root.register(self._validate_safe_value), "%P")
        ttk.Label(safe_frame, text="生命").pack(side="left")
        self.hp_safe_entry = ttk.Entry(safe_frame, width=5, validate="key", validatecommand=safe_digits)
        self.hp_safe_entry.insert(0, str(core.HP_SAFE_VALUE))
        self.hp_safe_entry.pack(side="left", padx=(6, 12))
        min_label = ttk.Label(safe_frame, text="最低魔法")
        min_label.pack(side="left")
        self.mp_min_entry = ttk.Entry(safe_frame, width=5, validate="key", validatecommand=safe_digits)
        self.mp_min_entry.insert(0, str(core.MP_SAFE_VALUE))
        self.mp_min_entry.pack(side="left", padx=(6, 12))
        refill_label = ttk.Label(safe_frame, text="补魔魔法")
        refill_label.pack(side="left")
        self.mp_refill_entry = ttk.Entry(safe_frame, width=5, validate="key",
                                         validatecommand=safe_digits)
        self.mp_refill_entry.insert(0, str(core.MP_REFILL_VALUE))
        self.mp_refill_entry.pack(side="left", padx=(6, 0))
        self._add_tip(safe_label,
                      "生命安全值：有角色生命低于它，按「自动血瓶」的设置补血，补不回来就暂停本组。\n"
                      "生命填 0 表示不检查生命。")
        min_text = "任意角色 mp 低于此数值，就执行补魔操作（勾了自动料理就吃料理，没勾就暂停本组）。\n填 0 表示不检查魔法。"
        self._add_tip(min_label, min_text)
        self._add_tip(self.mp_min_entry, min_text)
        refill_text = ("开始执行补魔操作时，把所有 mp 低于此数值的角色全补一遍。\n"
                       "一般来说，此数值 + 包里料理回魔的值 × 1.1 要小于当前角色的最大 mp，"
                       "否则会造成浪费。\n填 0 表示跟最低魔法一样。")
        self._add_tip(refill_label, refill_text)
        self._add_tip(self.mp_refill_entry, refill_text)

        # 第 2 行：自动吃料理（低于最低魔法时，从指定角色背包里用料理，把低于补魔魔法的人全补一遍）
        ttk.Label(form, text="自动料理：").grid(row=2, column=0, sticky="w", pady=4)
        food_frame = ttk.Frame(form)
        food_frame.grid(row=2, column=1, sticky="w", pady=4)
        self.auto_food_var = tk.BooleanVar(value=False)
        self.auto_food_check = ttk.Checkbutton(food_frame, text="魔法不足时自动吃料理",
                                               variable=self.auto_food_var,
                                               command=self._on_auto_item_change)
        self.auto_food_check.pack(side="left")
        self._add_tip(self.auto_food_check,
                      "勾上：有角色魔法低于最低魔法时，从下面这个角色的背包里吃料理，"
                      "把魔法低于补魔魔法的人全补一遍；补不回来才暂停该组。\n"
                      "不勾：低于最低魔法直接暂停该组，等你手动处理。")
        ttk.Label(food_frame, text="料理在").pack(side="left", padx=(12, 0))
        self.food_holder_var = tk.StringVar(value=self.holder_choices[0] if self.holder_choices else "")
        self.food_holder_combo = ttk.Combobox(food_frame, textvariable=self.food_holder_var,
                                              values=self.holder_choices, state="readonly", width=9)
        self.food_holder_combo.pack(side="left", padx=(4, 0))
        self._add_tip(self.food_holder_combo,
                      "料理放在哪个角色的背包里（只列当前已打开窗口的角色名）。")

        # 第 3 行：自动喝血瓶（低于生命安全值时，从指定角色背包里用血瓶）
        ttk.Label(form, text="自动血瓶：").grid(row=3, column=0, sticky="w", pady=4)
        potion_frame = ttk.Frame(form)
        potion_frame.grid(row=3, column=1, sticky="w", pady=4)
        self.auto_potion_var = tk.BooleanVar(value=False)
        self.auto_potion_check = ttk.Checkbutton(potion_frame, text="生命不足时自动喝血瓶",
                                                 variable=self.auto_potion_var,
                                                 command=self._on_auto_item_change)
        self.auto_potion_check.pack(side="left")
        self._add_tip(self.auto_potion_check,
                      "勾上：有角色生命低于生命安全值时，从这个角色背包里喝血瓶，"
                      "喝到安全线以上；补不回来才暂停该组。")
        ttk.Label(potion_frame, text="血瓶在").pack(side="left", padx=(12, 0))
        self.potion_holder_var = tk.StringVar(
            value=self.holder_choices[0] if self.holder_choices else "")
        self.potion_holder_combo = ttk.Combobox(potion_frame, textvariable=self.potion_holder_var,
                                                values=self.holder_choices, state="readonly", width=9)
        self.potion_holder_combo.pack(side="left", padx=(4, 0))
        self._add_tip(self.potion_holder_combo,
                      "血瓶放在哪个角色的背包里（只列当前已打开窗口的角色名）。")

        # 第 4 行：随机传送（是否有随机传送 + 暂停等人工走回 / 自动走回原位置 + 走回方案下拉）
        ttk.Label(form, text="随机传送：").grid(row=4, column=0, sticky="w", pady=4)
        teleport_frame = ttk.Frame(form)
        teleport_frame.grid(row=4, column=1, sticky="w", pady=4)
        self.teleport_var = tk.BooleanVar(value=TELEPORT_DEFAULT)
        self.teleport_check = ttk.Checkbutton(teleport_frame, text="该点有随机传送",
                                              variable=self.teleport_var,
                                              command=self._on_teleport_change)
        self.teleport_check.pack(side="left")
        self._add_tip(self.teleport_check,
                      "这个挂机点会被系统随机传送走。勾上后按右边的方式处理；"
                      "不勾就当成不会传送，坐标按正常走动推算。")
        self.teleport_mode_var = tk.StringVar(value=TELEPORT_HANDLE_DEFAULT)
        # 顺序：先「暂停等人工走回」，再「传送后自动走回原位置」
        self.teleport_manual_radio = ttk.Radiobutton(teleport_frame, text="暂停等人工",
                                                     value=core.TELEPORT_MANUAL,
                                                     variable=self.teleport_mode_var)
        self.teleport_manual_radio.pack(side="left", padx=(12, 0))
        self._add_tip(self.teleport_manual_radio,
                      "被传送后暂停本组，等你手动把角色走回原位再点继续。")
        self.teleport_auto_radio = ttk.Radiobutton(teleport_frame, text="自动走回原位",
                                                   value=core.TELEPORT_AUTO,
                                                   variable=self.teleport_mode_var)
        self.teleport_auto_radio.pack(side="left", padx=(8, 0))
        self._add_tip(self.teleport_auto_radio,
                      "被传送后自动按下面的走回方案走回原位置，期间不暂停。")
        ttk.Label(teleport_frame, text="方案").pack(side="left", padx=(10, 0))
        self.walk_back_plan_var = tk.StringVar(value=WALK_BACK_PLAN_DEFAULT)
        self.walk_back_plan_combo = ttk.Combobox(teleport_frame,
                                                 textvariable=self.walk_back_plan_var,
                                                 values=WALK_BACK_PLAN_OPTIONS,
                                                 state="readonly", width=6)
        self.walk_back_plan_combo.pack(side="left", padx=(4, 0))
        self._add_tip(self.walk_back_plan_combo,
                      "自动走回原位置时用哪套走法：魔大 / 坎村 / 砍猪 / 沙滩 / 石尼亚。"
                      "每套读工程目录 teleport.script 里自己那一行（坎村 kannabela、砍猪 pig、"
                      "魔大 magic_university、沙滩 beach、石尼亚 shiniya），按坐标点一个个走过去；"
                      "那行还是空的就先按老路线走一趟，并把经过的点记进去。")

        # 第 5 行：自动叠碎片（每个角色打满 N 场后，下一场进战斗时输入 /0）
        ttk.Label(form, text="自动叠碎片：").grid(row=5, column=0, sticky="w", pady=4)
        stack_frame = ttk.Frame(form)
        stack_frame.grid(row=5, column=1, sticky="w", pady=4)
        ttk.Label(stack_frame, text="每打满").pack(side="left")
        self.stack_every_entry = ttk.Entry(stack_frame, width=4, validate="key",
                                           validatecommand=(self.root.register(
                                               self._validate_battles), "%P"))
        self.stack_every_entry.insert(0, str(STACK_EVERY_DEFAULT))
        self.stack_every_entry.pack(side="left", padx=(4, 2))
        ttk.Label(stack_frame, text="场叠一次").pack(side="left")
        self._add_tip(self.stack_every_entry,
                      "每个角色各自计场次：打满这么多场战斗后，在它下一场战斗开始时输入 /0 回车，"
                      "把包里的水晶/魔石叠起来。填 0 表示不自动叠。")

        # 第 6 行：丢卡开关 + 方案（定时 / 指定次数）
        self.discard_var = tk.BooleanVar(value=False)
        ttk.Label(form, text="丢卡：").grid(row=6, column=0, sticky="w", pady=4)
        discard_frame = ttk.Frame(form)
        discard_frame.grid(row=6, column=1, sticky="w", pady=4)
        self.discard_check = ttk.Checkbutton(discard_frame, text="开启", variable=self.discard_var,
                                             command=self._on_discard_change)
        self.discard_check.pack(side="left")
        self.discard_mode_var = tk.StringVar(value=DISCARD_MODE_TIMER)
        self.discard_timer_radio = ttk.Radiobutton(discard_frame, text="定时",
                                                   value=DISCARD_MODE_TIMER,
                                                   variable=self.discard_mode_var,
                                                   command=self._on_discard_change)
        self.discard_timer_radio.pack(side="left", padx=(12, 0))
        self._add_tip(self.discard_timer_radio,
                      "按时间丢卡：脚本开始后过「首次」分钟丢第一轮，之后每隔「间隔」分钟丢一轮。")
        self.discard_battles_radio = ttk.Radiobutton(discard_frame, text="按次数",
                                                     value=DISCARD_MODE_BATTLES,
                                                     variable=self.discard_mode_var,
                                                     command=self._on_discard_change)
        self.discard_battles_radio.pack(side="left", padx=(6, 0))
        self._add_tip(self.discard_battles_radio,
                      "按场次丢卡：每个角色各自计场次，打满指定场数就只丢他这个角色的卡。")

        # 第 7 行：两种方案的参数（同一格里切换显示，窗口宽度不变）
        param_holder = ttk.Frame(form)
        param_holder.grid(row=7, column=1, sticky="w", pady=2)
        param_holder.columnconfigure(0, weight=1)
        self.minute_digits = (self.root.register(self._validate_minutes), "%P")

        self.discard_timer_frame = ttk.Frame(param_holder)
        self.discard_timer_frame.grid(row=0, column=0, sticky="w")
        ttk.Label(self.discard_timer_frame, text="首次").pack(side="left")
        self.discard_first_entry = ttk.Entry(self.discard_timer_frame, width=4, validate="key",
                                             validatecommand=self.minute_digits)
        self.discard_first_entry.insert(0, str(DISCARD_FIRST_MINUTES))
        self.discard_first_entry.pack(side="left", padx=(4, 2))
        ttk.Label(self.discard_timer_frame, text="分").pack(side="left")
        ttk.Label(self.discard_timer_frame, text="间隔").pack(side="left", padx=(12, 0))
        self.discard_interval_entry = ttk.Entry(self.discard_timer_frame, width=4, validate="key",
                                                validatecommand=self.minute_digits)
        self.discard_interval_entry.insert(0, str(DISCARD_INTERVAL_MINUTES))
        self.discard_interval_entry.pack(side="left", padx=(4, 2))
        ttk.Label(self.discard_timer_frame, text="分").pack(side="left")
        self._add_tip(self.discard_first_entry,
                      "脚本开始后第几分钟丢第一轮卡（从点「开始执行」算起）。")

        self.discard_battles_frame = ttk.Frame(param_holder)
        self.discard_battles_frame.grid(row=0, column=0, sticky="w")
        ttk.Label(self.discard_battles_frame, text="每个角色每打满").pack(side="left")
        self.discard_battles_entry = ttk.Entry(self.discard_battles_frame, width=4, validate="key",
                                               validatecommand=self.minute_digits)
        self.discard_battles_entry.insert(0, str(DISCARD_BATTLES_DEFAULT))
        self.discard_battles_entry.pack(side="left", padx=(4, 2))
        ttk.Label(self.discard_battles_frame, text="场丢一次").pack(side="left")
        self.discard_battles_frame.grid_remove()

        # 丢卡方案的补充说明随方案切换（挂在「开启」勾选框的 tooltip 上，不占界面）
        self.discard_tip = self._add_tip(self.discard_check, "")

        # ---- 第四页：运行状态（队长坐标、队伍状态各两栏并排，下面角色血魔表）----
        status_page = ttk.Frame(self.notebook, padding=(10, 8))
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
            ttk.Label(coord_frame, textvariable=var, anchor="w", width=36).pack(fill="x")
            self.coord_vars.append(var)

        # 右边：队伍状态（按 MAX_SLOTS 行占位，队伍数量变化时不挤动下面的表）
        party_frame = ttk.Frame(top_frame)
        party_frame.pack(side="left", anchor="n", padx=(12, 0))
        ttk.Label(party_frame, text="队伍状态：").pack(anchor="w")
        self.party_var = tk.StringVar(value="")
        ttk.Label(party_frame, textvariable=self.party_var, justify="left", anchor="w",
                  width=44).pack(fill="x")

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
                ttk.Label(block_frame, text=text, width=14 if col == 0 else 9,
                          anchor="w" if col == 0 else "center").grid(row=0, column=col,
                                                                     sticky="ew")
            for row in range(half):
                index = block * half + row
                name_lbl = ttk.Label(block_frame, text="", width=14, anchor="w")
                hp_lbl = ttk.Label(block_frame, text="", width=9, anchor="center",
                                   foreground=HP_COLOR)
                mp_lbl = ttk.Label(block_frame, text="", width=9, anchor="center",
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

        self._apply_preset(default_preset_name())     # 默认填入内置「海底一楼」
        # 启动时也按当前勾选把联动做一遍（未勾选“随机传送”时，后面的选项一开始就该是灰的）
        self._on_teleport_change()
        self._on_mode_change()
        # 先按 6 行占好队伍状态的高度，文字变化时不会挤动别的控件
        self._set_party_text(self._plan_lines())

        # 窗口固定 640x480（用户要求）：说明文字全部收进 tooltip，布局按这个尺寸排
        self._win_width = WINDOW_WIDTH
        self._fit_window_height()

        self._refresh_job = None
        self._on_auto_item_change()      # 未勾选时把持有角色下拉灰掉
        self._on_discard_change()        # 未勾选时把丢卡方案与时间/场数灰掉

        # ---- 全局开始/暂停/继续快捷键 Ctrl+Z：游戏窗口在前台时也生效 ----
        self._hotkey_queue = queue.Queue()
        self._hotkey_job = None
        self._hotkey = hotkey_watcher.PauseHotkey(on_hotkey=self._queue_pause_hotkey)
        self._hotkey.start()
        if not self._hotkey.ready.wait(2.0) or self._hotkey.error:
            # 装不上就只靠界面窗口有焦点时的绑定，并在日志里说清楚原因
            sys.stderr.write(f"[快捷键] {self._hotkey.error or '键盘钩子启动超时'}\n")
        # 自己窗口有焦点时的兜底绑定（钩子被系统权限挡住时也能用）
        self.root.bind_all("<Control-z>", self._on_pause_hotkey_event)
        self.root.bind_all("<Control-Z>", self._on_pause_hotkey_event)
        self._poll_hotkey()

        self.refresh_stats()
        self._drain_log()

    # ============ 全局暂停快捷键 ============

    def _queue_pause_hotkey(self):
        """钩子线程的回调：只塞标记，绝不直接碰界面。"""
        self._hotkey_queue.put(True)

    def _on_pause_hotkey_event(self, _event=None):
        """界面窗口有焦点时按 Ctrl+Z：等同点一次主按钮。"""
        self._pause_by_hotkey()
        return "break"

    def _poll_hotkey(self):
        """界面线程按 HOTKEY_POLL_MS 查一次有没有按过快捷键。"""
        fired = False
        while True:
            try:
                self._hotkey_queue.get_nowait()
                fired = True
            except queue.Empty:
                break
        if fired:
            self._pause_by_hotkey()
        self._hotkey_job = self.root.after(HOTKEY_POLL_MS, self._poll_hotkey)

    def _pause_by_hotkey(self):
        """Ctrl+Z 就是主按钮：未开始→开始执行，运行中→暂停，暂停中→继续。"""
        if self.state == "running":
            core.log("收到快捷键 Ctrl+Z：暂停全部组", color="yellow")
            self._pause("快捷键 Ctrl+Z")
        elif self.state == "paused":
            core.log("收到快捷键 Ctrl+Z：继续全部组", color="yellow")
            self._resume()
        elif self.state == "idle":
            core.log("收到快捷键 Ctrl+Z：开始执行", color="yellow")
            self.on_start_or_pause()          # 与点「开始执行」同一条路径（含全部校验）
        else:
            core.log("收到快捷键 Ctrl+Z：正在收尾，这次忽略", color="white")

    def _fit_window_height(self):
        """固定窗口大小：640x480，不再按标签页内容伸缩（切换页签不跳窗口）。"""
        self.root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}")

    def _add_tip(self, widget, text):
        """给控件挂一条悬停说明，返回控件本身方便链式写。"""
        tip = _Tooltip(widget, text)
        if not hasattr(self, "_tooltips"):
            self._tooltips = []
        self._tooltips.append(tip)
        return tip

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

    def _validate_battles(self, proposed):
        """自动叠碎片的场次输入框：只允许数字，最多 4 位（0 表示不自动叠碎片）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 4)

    def _on_teleport_change(self):
        """勾选/取消“该挂机点有随机传送”时，联动两种处理方式与走回方案是否可以选。"""
        enabled = self.inputs_enabled and bool(self.teleport_var.get())
        state = "normal" if enabled else "disabled"
        self.teleport_auto_radio.config(state=state)
        self.teleport_manual_radio.config(state=state)
        self.walk_back_plan_combo.config(state="readonly" if enabled else "disabled")

    def _on_locate_change(self, _event=None):
        """选「不重新定位」时：那一场怎么回等待画面就没意义了，置灰并固定为等它自己消失。

        不定位模式下点中央没有任何好处（一共只会在端点定位几次），
        而点中央次数多了容易掉线，所以直接不给选。
        """
        never = locate_every_value(self.locate_every_var.get()) <= 0
        if never:
            self.locate_mode_var.set(core.LOCATE_MODE_WAIT)
        state = "disabled" if never else "normal"
        self.locate_wait_radio.config(state=state)
        self.locate_click_radio.config(state=state)
        self.locate_every_unit.config(text="（不按次数定位）" if never else "次战斗定位一次")
        if never:
            hint = (f"不定位：全程按推算坐标走；路线模式走到路线端点、中心点模式连续 "
                    f"{self.center_miss_var.get() or CENTER_MISS_DEFAULT} 次没进战斗，"
                    f"才回等待画面读一次坐标")
        elif self.mode_var.get() == core.MODE_ROUTE:
            hint = "其余场次点结算画面四周的方向点走一格接下一场，按推算坐标；走到路线点也强制校准"
        else:
            hint = ("中心点模式：按预生成的 100 步路径一格一格走，"
                    "走完整条路径就重新定位并重新生成；每步都在结算画面点方向点")
        self.locate_tip.set_text(hint)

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
            self.chooser_combo.set(default_preset_name())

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
        self._set_entry(self.mp_min_entry, data["mp_safe"])
        self._set_entry(self.mp_refill_entry, data.get("mp_refill", core.MP_REFILL_VALUE))

        # 重新定位（不重新定位 / 每 1~10 次）+ 端点容差 + 连续无战斗次数
        self.locate_every_var.set(locate_every_text(data.get("locate_every", LOCATE_EVERY_DEFAULT)))
        self.locate_mode_var.set(data.get("locate_mode", LOCATE_MODE_DEFAULT))
        self.route_tolerance_var.set(str(data.get("route_tolerance", ROUTE_TOLERANCE_DEFAULT)))
        self.center_miss_var.set(str(data.get("center_miss_limit", CENTER_MISS_DEFAULT)))

        # 随机传送 + 走回方案
        self.teleport_var.set(bool(data.get("teleport", TELEPORT_DEFAULT)))
        self.teleport_mode_var.set(data.get("teleport_handle", TELEPORT_HANDLE_DEFAULT))
        self.walk_back_plan_var.set(data.get("walk_back_plan", WALK_BACK_PLAN_DEFAULT))

        # 自动料理 / 血瓶
        self.auto_food_var.set(bool(data.get("auto_food", False)))
        self._set_combo(self.food_holder_combo, self.food_holder_var,
                        data.get("food_holder", ""), self.holder_choices)
        self.auto_potion_var.set(bool(data.get("auto_potion", False)))
        self._set_combo(self.potion_holder_combo, self.potion_holder_var,
                        data.get("potion_holder", ""), self.holder_choices)

        # 自动叠碎片：每打满几场叠一次（0 表示不叠）
        self._set_entry(self.stack_every_entry,
                        data.get("stack_every", STACK_EVERY_DEFAULT))

        # 丢卡：方案（定时 / 指定次数）+ 定时首次间隔 + 指定场数
        self.discard_var.set(bool(data.get("discard", False)))
        mode = data.get("discard_mode", DISCARD_MODE_TIMER)
        self.discard_mode_var.set(mode if mode in (DISCARD_MODE_TIMER, DISCARD_MODE_BATTLES)
                                  else DISCARD_MODE_TIMER)
        self._set_entry(self.discard_first_entry,
                        data.get("discard_first", DISCARD_FIRST_MINUTES))
        self._set_entry(self.discard_interval_entry,
                        data.get("discard_interval", DISCARD_INTERVAL_MINUTES))
        self._set_entry(self.discard_battles_entry,
                        data.get("discard_battles", DISCARD_BATTLES_DEFAULT))

        self._on_teleport_change()
        self._on_locate_change()
        self._on_mode_change()
        self._on_auto_item_change()
        self._on_discard_change()

    def _set_combo(self, combo, var, value, choices):
        """把下拉切到 value（不在候选里就退回第一个候选）。"""
        if value not in choices:
            value = choices[0] if choices else ""
        var.set(value)
        combo.set(value)

    @staticmethod
    def _window_name_choices():
        """料理/血瓶「放在谁包里」的候选：当前已打开的游戏窗口角色名。"""
        return discover_names()

    # ============ 保存预设 ============

    def _preset_name_for_save(self) -> str:
        """「保存为预设」对话框的默认名字：就是下拉里当前选中的那个预设。

        内置预设不允许覆盖，所以当前选中的是内置预设时填「名字 + 副本」，
        用户在弹框里直接回车就能存成一份自己的预设，不用先删掉再重打。
        """
        current = self.chooser_combo.get().strip()
        if not current or current == "自定义":
            current = default_preset_name()
        if current in presets_lib.BUILTIN_PRESETS:
            return f"{current}副本"
        return current

    def _on_save_preset(self):
        """把界面上「开始执行」以上的全部设置存成一组自定义预设。"""
        if not self.inputs_enabled:
            messagebox.showinfo("提示", "脚本运行中不能保存预设，请先停止脚本")
            return
        # initialvalue：弹框里预填当前预设名，并且整段选中（Tk 会 select_range 全选），
        # 想改名直接输入就覆盖，想沿用现有名字直接回车
        name = simpledialog.askstring("保存预设", "给这套设置起个名字：", parent=self.root,
                                      initialvalue=self._preset_name_for_save())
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

    def _on_delete_preset(self):
        """删除下拉里当前选中的预设（内置预设不能删）。"""
        if not self.inputs_enabled:
            messagebox.showinfo("提示", "脚本运行中不能删除预设，请先停止脚本")
            return
        name = self.chooser_combo.get().strip()
        if name in ("", "自定义"):
            messagebox.showinfo("提示", "请先在下拉里选中要删除的预设")
            return
        if name in presets_lib.BUILTIN_PRESETS:
            messagebox.showinfo("提示", f"「{name}」是内置预设，不能删除")
            return
        if presets_lib.get_preset(name) is None:
            messagebox.showinfo("提示", f"找不到预设「{name}」")
            return
        if not messagebox.askyesno("删除预设", f"确定删除预设「{name}」吗？", parent=self.root):
            return
        try:
            deleted = presets_lib.delete_user_preset(name)
        except OSError as exc:
            messagebox.showerror("删除失败", f"写预设文件失败：{exc}")
            return
        if not deleted:
            messagebox.showinfo("提示", f"「{name}」是内置预设，不能删除")
            return
        self._refresh_preset_choices(default_preset_name())
        messagebox.showinfo("已删除", f"预设「{name}」已删除")

    def _collect_preset_data(self):
        """把界面上的当前设置打包成一份预设数据（字段与 fight_presets.py 一致）。"""
        need = runner.total_windows(self.sizes)
        names = [slot.get().strip() for slot in self.name_slots[:need] if slot.get().strip()]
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

        hp_safe = self._read_nonneg_int(self.hp_safe_entry, "生命安全值")
        if hp_safe is None:
            return None
        mp_safe = self._read_nonneg_int(self.mp_min_entry, "最低魔法")
        if mp_safe is None:
            return None
        mp_refill = self._read_nonneg_int(self.mp_refill_entry, "补魔魔法")
        if mp_refill is None:
            return None
        if mp_refill > 0 and mp_safe > 0 and mp_refill < mp_safe:
            messagebox.showerror(
                "输入错误",
                f"补魔魔法（{mp_refill}）不能小于最低魔法（{mp_safe}）：\n"
                f"补魔是要把魔法补回去，目标值得比最低线高；填 0 表示跟最低魔法一样")
            return None
        discard_first = self._read_nonneg_int(self.discard_first_entry, "丢卡首次时间")
        if discard_first is None:
            return None
        discard_interval = self._read_nonneg_int(self.discard_interval_entry, "丢卡间隔")
        if discard_interval is None:
            return None
        discard_battles = self._read_positive_int(self.discard_battles_entry, "丢卡场数")
        if discard_battles is None:
            return None
        stack_every = self._read_nonneg_int(self.stack_every_entry, "自动叠碎片的场次")
        if stack_every is None:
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
            "mp_refill": mp_refill,
            "locate_every": locate_every_value(self.locate_every_var.get()),
            "locate_mode": self.locate_mode_var.get(),
            "route_tolerance": int(self.route_tolerance_var.get() or ROUTE_TOLERANCE_DEFAULT),
            "center_miss_limit": int(self.center_miss_var.get() or CENTER_MISS_DEFAULT),
            "teleport": bool(self.teleport_var.get()),
            "teleport_handle": self.teleport_mode_var.get(),
            "walk_back_plan": self.walk_back_plan_var.get(),
            "auto_food": bool(self.auto_food_var.get()),
            "food_holder": self.food_holder_var.get(),
            "auto_potion": bool(self.auto_potion_var.get()),
            "potion_holder": self.potion_holder_var.get(),
            "discard": bool(self.discard_var.get()),
            "discard_mode": self.discard_mode_var.get(),
            "discard_first": discard_first,
            "discard_interval": discard_interval,
            "discard_battles": discard_battles,
            "stack_every": stack_every,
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
        """读 A~D 四组路线坐标：两格都空跳过；只填一半或非整数报错；至少两点且不重复。

        路线坐标是地图格坐标，允许是 0（有些地图的边角就是 0），所以按非负整数校验。
        """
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
            if not raw_east.isdigit() or not raw_south.isdigit():
                messagebox.showerror("输入错误",
                                     f"路线点 {tag} 必须填两个非负整数（可以填 0）："
                                     f"当前 东 {raw_east}、南 {raw_south}")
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
        self._on_locate_change()      # 灰字说明按模式换说法（路线端点校准 / 100 步路径）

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
        self.delete_preset_btn.config(state="normal" if enabled else "disabled")
        self.preset_combo.config(state="readonly" if enabled else "disabled")
        self.range_combo.config(state="readonly" if enabled else "disabled")
        for entry in (self.east_entry, self.south_entry, self.hp_safe_entry, self.mp_min_entry,
                      self.mp_refill_entry,
                      self.stack_every_entry,
                      self.discard_first_entry, self.discard_interval_entry,
                      self.discard_battles_entry,
                      *[e for pair in self.route_entries for e in pair]):
            entry.config(state="normal" if enabled else "disabled")
        for combo in self.name_slots:
            combo.config(state="normal" if enabled else "disabled")
        self.discard_check.config(state="normal" if enabled else "disabled")
        self.auto_food_check.config(state="normal" if enabled else "disabled")
        self.auto_potion_check.config(state="normal" if enabled else "disabled")
        self.locate_every_combo.config(state="readonly" if enabled else "disabled")
        self.route_tolerance_combo.config(state="readonly" if enabled else "disabled")
        self.center_miss_combo.config(state="readonly" if enabled else "disabled")
        self.locate_wait_radio.config(state="normal" if enabled else "disabled")
        self.locate_click_radio.config(state="normal" if enabled else "disabled")
        self.teleport_check.config(state="normal" if enabled else "disabled")
        if not enabled:
            self.shake_check.config(state="disabled")
            self.shake_range_combo.config(state="disabled")
        if enabled:
            self._on_preset_change()
            self._on_mode_change()
            self._on_teleport_change()
            self._on_locate_change()
            self._on_auto_item_change()
            self._on_discard_change()
        else:
            self.teleport_auto_radio.config(state="disabled")
            self.teleport_manual_radio.config(state="disabled")
            self.walk_back_plan_combo.config(state="disabled")
            self.discard_timer_radio.config(state="disabled")
            self.discard_battles_radio.config(state="disabled")
            self.food_holder_combo.config(state="disabled")
            self.potion_holder_combo.config(state="disabled")

    def _on_auto_item_change(self):
        """料理/血瓶的持有角色下拉：只有勾了该项（且脚本没在跑）才可选。"""
        food_state = ("readonly" if (self.inputs_enabled and self.auto_food_var.get())
                      else "disabled")
        potion_state = ("readonly" if (self.inputs_enabled and self.auto_potion_var.get())
                        else "disabled")
        self.food_holder_combo.config(state=food_state)
        self.potion_holder_combo.config(state=potion_state)

    def _on_discard_change(self):
        """丢卡方案联动：定时方案显示首次/间隔，指定次数方案显示场数；未勾选两行都隐掉。"""
        enabled = self.inputs_enabled and bool(self.discard_var.get())
        timer_mode = self.discard_mode_var.get() == DISCARD_MODE_TIMER
        self.discard_timer_radio.config(state="normal" if enabled else "disabled")
        self.discard_battles_radio.config(state="normal" if enabled else "disabled")
        for widget in (self.discard_first_entry, self.discard_interval_entry,
                       self.discard_battles_entry):
            widget.config(state="disabled")
        if enabled and timer_mode:
            self.discard_battles_frame.grid_remove()
            self.discard_timer_frame.grid()
            for widget in (self.discard_first_entry, self.discard_interval_entry):
                widget.config(state="normal")
        elif enabled:
            self.discard_timer_frame.grid_remove()
            self.discard_battles_frame.grid()
            self.discard_battles_entry.config(state="normal")
        else:
            self.discard_timer_frame.grid_remove()
            self.discard_battles_frame.grid_remove()
        self.discard_tip.set_text(self._discard_hint_text(enabled, timer_mode))

    @staticmethod
    def _discard_hint_text(enabled, timer_mode):
        """丢卡区的灰字说明。"""
        if not enabled:
            return "（勾「开启」后按选定方案丢卡；丢到哪个窗口只停那一个，其它窗口照常打）"
        if timer_mode:
            return "（定时到点把每个窗口都丢一遍）"
        return "（指定次数：每个角色各自计场次，谁打满就丢谁的卡）"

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
        mp_safe = self._read_nonneg_int(self.mp_min_entry, "最低魔法")
        if mp_safe is None:
            return
        mp_refill = self._read_nonneg_int(self.mp_refill_entry, "补魔魔法")
        if mp_refill is None:
            return
        if mp_refill > 0 and mp_safe > 0 and mp_refill < mp_safe:
            messagebox.showerror(
                "输入错误",
                f"补魔魔法（{mp_refill}）不能小于最低魔法（{mp_safe}）：\n"
                f"补魔是要把魔法补回去，目标值得比最低线高；填 0 表示跟最低魔法一样")
            return

        # 自动叠碎片：0 表示不叠；其它值必须是非负整数
        stack_every = self._read_nonneg_int(self.stack_every_entry, "自动叠碎片的场次")
        if stack_every is None:
            return

        # 丢卡：勾选时按方案校验输入框，不勾选时用默认值占位
        discard_mode = self.discard_mode_var.get()
        discard_battles = DISCARD_BATTLES_DEFAULT
        if self.discard_var.get():
            if discard_mode == DISCARD_MODE_BATTLES:
                discard_battles = self._read_positive_int(self.discard_battles_entry,
                                                          "丢卡场数（每打多少场）")
                if discard_battles is None:
                    return
                first_minutes = DISCARD_FIRST_MINUTES
                interval_minutes = DISCARD_INTERVAL_MINUTES
            else:
                discard_mode = DISCARD_MODE_TIMER
                first_minutes = self._read_positive_int(self.discard_first_entry,
                                                        "首次丢卡时间（分钟）")
                if first_minutes is None:
                    return
                interval_minutes = self._read_positive_int(self.discard_interval_entry,
                                                           "丢卡间隔（分钟）")
                if interval_minutes is None:
                    return
        else:
            discard_mode = DISCARD_MODE_TIMER
            first_minutes = DISCARD_FIRST_MINUTES
            interval_minutes = DISCARD_INTERVAL_MINUTES
        discard_first_seconds = first_minutes * 60
        discard_interval_seconds = interval_minutes * 60

        # 自动料理 / 血瓶：勾了就必须选持有角色
        auto_food = bool(self.auto_food_var.get())
        auto_potion = bool(self.auto_potion_var.get())
        food_holder = self.food_holder_var.get() if auto_food else ""
        potion_holder = self.potion_holder_var.get() if auto_potion else ""
        if auto_food and not food_holder:
            messagebox.showerror("输入错误", "勾了「自动料理」就必须选料理在哪个角色的背包里")
            return
        if auto_potion and not potion_holder:
            messagebox.showerror("输入错误", "勾了「自动血瓶」就必须选血瓶在哪个角色的背包里")
            return

        # 重新定位：不重新定位(0) / 每 1~10 次；端点容差 1~3 格；连续无战斗次数 1~5
        locate_every = locate_every_value(self.locate_every_var.get())
        locate_mode = self.locate_mode_var.get() or LOCATE_MODE_DEFAULT
        if locate_every <= 0:
            # 不按次数定位时只有走到端点才定位一次，没几次可点，一律等结算自己消失
            locate_mode = core.LOCATE_MODE_WAIT
        route_tolerance = int(self.route_tolerance_var.get() or ROUTE_TOLERANCE_DEFAULT)
        center_miss_limit = int(self.center_miss_var.get() or CENTER_MISS_DEFAULT)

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
                           hp_safe=hp_safe, mp_safe=mp_safe, mp_refill=mp_refill,
                           mode=mode, route_points=route_points,
                           locate_every=locate_every, locate_mode=locate_mode,
                           route_tolerance=route_tolerance,
                           center_miss_limit=center_miss_limit,
                           teleport=teleport_enabled,
                           teleport_handle=teleport_handle,
                           walk_back_plan=walk_back_plan,
                           auto_food=auto_food, food_holder=food_holder,
                           auto_potion=auto_potion, potion_holder=potion_holder,
                           stack_every=stack_every,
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
        self.discard_mode = discard_mode
        self.discard_battles = discard_battles
        core.reset_current_stage()
        self.completed = False
        self.fail_reason = None
        self.elapsed_base = 0.0
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set("运行中")
        self.start_btn.config(text=BTN_PAUSE, state="normal")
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
            lines.append(f"{label}（{'、'.join(members)}）")
        return lines

    def _pause(self, reason=""):
        """暂停全部组（reason 非空表示自动暂停的原因）。"""
        if self.manager is not None:
            self.manager.pause()
        self._freeze_timer()
        self.state = "paused"
        self.state_var.set("暂停中")
        self.start_btn.config(text=BTN_RESUME)

    def _resume(self):
        """继续全部组（同时清掉自动暂停的原因）。"""
        if self.manager is not None:
            self.manager.resume()
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set("运行中")
        self.start_btn.config(text=BTN_PAUSE)

    def _stop(self):
        """停止全部组，等后台线程收尾后界面复位。"""
        if self.manager is not None:
            self.manager.stop()
        self._freeze_timer()
        self.state = "stopping"
        self.state_var.set("停止中")
        self.start_btn.config(text=BTN_START, state="disabled")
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
        if self._hotkey_job is not None:
            try:
                self.root.after_cancel(self._hotkey_job)
            except Exception:
                pass
            self._hotkey_job = None
        if getattr(self, "_hotkey", None) is not None:
            self._hotkey.stop()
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
                          discard_interval=self.discard_interval_seconds,
                          discard_mode=getattr(self, "discard_mode", DISCARD_MODE_TIMER),
                          discard_battles=getattr(self, "discard_battles",
                                                  DISCARD_BATTLES_DEFAULT))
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
                self.start_btn.config(text=BTN_START, state="normal")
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
            self.start_btn.config(text=BTN_START, state="normal")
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
            self.start_btn.config(text=BTN_START, state="normal")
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
