"""auto_walk_fight 的启动界面：选窗口、选走动模式、设坐标/范围/安全血魔，开始/暂停/继续，底部状态栏显示运行时长与战斗次数。

界面结构：
    第 1 行：主窗口角色名（下拉菜单，自动列出已打开的游戏窗口角色，也可手动输入）｜行走范围（1~10）
    第 2 行：自动行走的中心坐标（东、南两个正整数输入框）｜主窗口当前坐标（实时刷新）
    第 3 行：走动模式（中心点模式 / 路线模式；切模式时自动禁用不相关输入）
    第 4 行：路线坐标（A~D 四组，按 A→B→C→D→A 循环走，至少填 A、B；留空的组合不参与）
    第 5 行：安全血魔（生命安全值、魔法安全值，低于该值暂停脚本，0 表示不检查）
    第 6 行：主按钮（开始执行 → 暂停 → 继续）+ 停止按钮（真正结束本轮挂机）
    底部状态栏：已运行时长、已战斗次数、当前状态（运行中显示实际画面阶段
                等待中/战斗中/结算中，点暂停显示暂停中，点停止显示停止中，
                结束后显示已停止；血魔低于安全值会自动暂停并注明是哪个角色；
                与 auto_heal.py 同一套实现方式：界面线程每秒轮询一次 StringVar 刷新，
                弹窗也在界面线程里弹）

真正的挂机逻辑全在 auto_walk_fight.py 里，本文件只负责界面与状态机。
"""

import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox, ttk

import auto_walk_fight as runner
from window_utils import find_windows_by_title

# 游戏窗口标题形如“唯有魔力   [怀旧区 V]--申留真”，取“--”之后的角色名；
# 一个窗口都没开时也能在下拉里先选到这些名字
DEFAULT_NAMES = ("申留真", "李彩领", "Lia", "申侑娜")
# 走动范围的下拉取值
RANGE_OPTIONS = tuple(str(n) for n in range(1, 11))
# 状态栏刷新周期（毫秒）
STATUS_REFRESH_MS = 1000
# 角色血魔表：后台读值周期（秒）与表格最多显示的角色数
HPMP_READ_INTERVAL = 2.0
HPMP_TABLE_ROWS = 5
# 当前坐标连续读不到多少次之后才标“（上次）”：状态栏每秒刷一次，3 次即约 3 秒。
# 等待->战斗、战斗->结算的黑屏只有一帧，靠这个阈值让它不至于让界面闪一下。
COORD_STALE_AFTER = 3
# 血魔表配色：生命绿色、魔法蓝色
HP_COLOR = "#0a7d32"
MP_COLOR = "#1f5fd0"


def discover_names():
    """列出已打开的游戏窗口角色名；解析不到时退回默认名单。"""
    names = []
    for _, title in find_windows_by_title("唯有魔力"):
        if "--" not in title:
            continue
        name = title.rsplit("--", 1)[-1].strip()
        if name and name not in names:
            names.append(name)
    for name in DEFAULT_NAMES:
        if name not in names:
            names.append(name)
    return names


def format_duration(seconds):
    """把秒数格式化为 HH:MM:SS。"""
    seconds = int(max(0, seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class WalkFightApp:
    """界面状态机：空闲 -> 运行中 <-> 暂停中 -> 停止中 -> 空闲。

    运行中状态栏显示后台实际画面阶段（等待中 / 战斗中 / 结算中），点暂停显示暂停中，
    点停止显示停止中，后台线程收尾后显示已停止。
    主按钮：开始执行 → 暂停 → 继续，只负责启动/暂停/继续；
    暂停只是置位 pause_event 让挂机循环停在两轮动作之间，不打断已在执行的点击；
    停止按钮置位 stop_event 让挂机循环退出（关窗口同样是停止）。
    """

    def __init__(self, root):
        self.root = root
        self.state = "idle"              # idle / running / paused / stopping
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.worker = None
        self.completed = False           # 后台线程是否已结束（由界面线程消费）
        self.fail_reason = None          # 启动/运行失败原因（由界面线程弹窗）
        self.elapsed_base = 0.0          # 已累计的运行秒数（暂停/停止时结算进这里）
        self.run_start = None            # 本次运行段落起点；暂停/停止时为 None

        root.title("自动遇敌挂机配置")
        root.resizable(False, False)

        # 底部状态栏：已运行 | 已战斗 | 状态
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

        # 角色血魔表：实时显示各角色窗口的生命/魔法，生命绿色字、魔法蓝色字
        # （Treeview 只能整行一个前景色，所以这里用固定 5 行的 Label 网格，生命/魔法各自上色）
        table_frame = ttk.Frame(root, padding=(16, 0, 16, 8))
        table_frame.pack(side="bottom", fill="x")
        ttk.Label(table_frame, text="角色血魔：").grid(row=0, column=0, columnspan=3,
                                                    sticky="w", pady=(0, 4))
        for col, text in enumerate(("角色", "生命", "魔法")):
            ttk.Label(table_frame, text=text, width=16 if col == 0 else 12,
                      anchor="w" if col == 0 else "center").grid(row=1, column=col, sticky="ew")
        self.hpmp_cells = []             # 固定 HPMP_TABLE_ROWS 行：[(角色, 生命, 魔法) 三个 Label]
        for row in range(HPMP_TABLE_ROWS):
            name_lbl = ttk.Label(table_frame, text="", width=16, anchor="w")
            hp_lbl = ttk.Label(table_frame, text="", width=12, anchor="center", foreground=HP_COLOR)
            mp_lbl = ttk.Label(table_frame, text="", width=12, anchor="center", foreground=MP_COLOR)
            name_lbl.grid(row=2 + row, column=0, sticky="ew")
            hp_lbl.grid(row=2 + row, column=1, sticky="ew")
            mp_lbl.grid(row=2 + row, column=2, sticky="ew")
            self.hpmp_cells.append((name_lbl, hp_lbl, mp_lbl))
        table_frame.columnconfigure(0, weight=1)
        # 血魔数据由后台监控线程写入（键为 hwnd，值为 (角色名, 当前生命, 最大生命, 当前魔法, 最大魔法)）
        self.hpmp_snapshot = {}
        self._hpmp_failing_names = []     # 上一轮读不到血魔的角色名（用于后台日志只记转折点）
        # 角色窗口列表只在界面线程枚举（EnumWindows/GetWindowText 会给自己进程的窗口发消息，
        # 没有消息循环的线程里调会死锁），后台线程只按这份列表去读像素
        self.hpmp_windows = self._collect_hpmp_windows()
        self._hpmp_stop = threading.Event()
        self._hpmp_thread = None
        self._start_hpmp_monitor()

        form = ttk.Frame(root, padding=16)
        form.pack(fill="both", expand=True)
        form.columnconfigure(0, weight=0)
        form.columnconfigure(1, weight=1)

        # 第 1 行：主窗口角色名（下拉菜单）+ 行走范围（1~10 下拉菜单）
        ttk.Label(form, text="主窗口角色名：").grid(row=0, column=0, sticky="w", pady=6)
        top_frame = ttk.Frame(form)
        top_frame.grid(row=0, column=1, sticky="w", pady=6)
        names = discover_names()
        self.name_combo = ttk.Combobox(top_frame, width=12, values=names, state="normal")
        self.name_combo.set(names[0] if names else "")
        self.name_combo.pack(side="left")
        # 角色名右边：行走范围（1~10 下拉菜单）
        ttk.Separator(top_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Label(top_frame, text="行走范围：").pack(side="left")
        self.range_combo = ttk.Combobox(top_frame, width=4, values=RANGE_OPTIONS, state="readonly")
        self.range_combo.set(str(runner.RANDOM_MOVE_SIZE))
        self.range_combo.pack(side="left", padx=(4, 0))

        # 第 2 行：中心坐标（东、南正整数）+ 主窗口当前坐标
        ttk.Label(form, text="中心坐标：").grid(row=1, column=0, sticky="w", pady=6)
        coord_frame = ttk.Frame(form)
        coord_frame.grid(row=1, column=1, sticky="ew", pady=6)
        digits_only = (self.root.register(self._validate_digits), "%P")
        ttk.Label(coord_frame, text="东").pack(side="left")
        self.east_entry = ttk.Entry(coord_frame, width=4, validate="key", validatecommand=digits_only)
        self.east_entry.insert(0, str(runner.CENTER_POSITION[0]))
        self.east_entry.pack(side="left", padx=(4, 10))
        ttk.Label(coord_frame, text="南").pack(side="left")
        self.south_entry = ttk.Entry(coord_frame, width=4, validate="key", validatecommand=digits_only)
        self.south_entry.insert(0, str(runner.CENTER_POSITION[1]))
        self.south_entry.pack(side="left", padx=(4, 0))

        # 中心坐标右边：所选主窗口的当前坐标（界面线程每秒刷新一次）
        ttk.Separator(coord_frame, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Label(coord_frame, text="当前坐标：").pack(side="left")
        self.cur_coord_var = tk.StringVar(value="东 --  南 --")
        self._last_coord = None          # (角色名, 东, 南)：坐标面板被挡时用上次读到的值
        self._coord_fail_count = 0       # 连续读不到坐标的次数（黑屏过渡帧只跳 1 次）
        # 坐标值放在固定像素宽度的槽里：出现“（上次）”时不会把窗口撑宽/缩窄
        guard_font = tkfont.nametofont("TkDefaultFont")
        slot_width = max(guard_font.measure("东 999  南 999（上次）"),
                         guard_font.measure("东 --  南 --")) + 8
        coord_slot = tk.Frame(coord_frame, width=slot_width, height=guard_font.metrics("linespace") + 6,
                              bd=0, highlightthickness=0)
        coord_slot.pack(side="left")
        coord_slot.pack_propagate(False)
        ttk.Label(coord_slot, textvariable=self.cur_coord_var, anchor="w").pack(side="left", fill="both")

        # 第 3 行：走动模式（中心点范围 / 路线循环；切模式时自动禁用不相关输入）
        ttk.Label(form, text="走动模式：").grid(row=2, column=0, sticky="w", pady=6)
        mode_frame = ttk.Frame(form)
        mode_frame.grid(row=2, column=1, sticky="w", pady=6)
        self.mode_var = tk.StringVar(value=runner.MODE_CENTER)
        ttk.Radiobutton(mode_frame, text="中心点模式", value=runner.MODE_CENTER,
                        variable=self.mode_var, command=self._on_mode_change).pack(side="left")
        ttk.Radiobutton(mode_frame, text="路线模式", value=runner.MODE_ROUTE,
                        variable=self.mode_var, command=self._on_mode_change).pack(side="left",
                                                                              padx=(14, 0))
        ttk.Label(mode_frame, text="（路线按 A→B→C→D→A 循环走，至少填 A、B 两点）",
                  foreground="#666666").pack(side="left", padx=(14, 0))

        # 第 4 行：路线模式的坐标点（A~D 两行两列；留空的行不参与，只填一半会报错）
        ttk.Label(form, text="路线坐标：").grid(row=3, column=0, sticky="w", pady=6)
        route_frame = ttk.Frame(form)
        route_frame.grid(row=3, column=1, sticky="w", pady=6)
        self.route_entries = []          # [(东Entry, 南Entry), ...] 按 A、B、C、D 顺序
        for index, tag in enumerate("ABCD"):
            row, col = divmod(index, 2)
            cell = ttk.Frame(route_frame)
            cell.grid(row=row, column=col, sticky="w", padx=(0, 24), pady=(0, 4))
            ttk.Label(cell, text=f"{tag} 东").pack(side="left")
            route_east = ttk.Entry(cell, width=4, validate="key", validatecommand=digits_only)
            route_east.pack(side="left", padx=(4, 8))
            ttk.Label(cell, text="南").pack(side="left")
            route_south = ttk.Entry(cell, width=4, validate="key", validatecommand=digits_only)
            route_south.pack(side="left", padx=(4, 0))
            self.route_entries.append((route_east, route_south))

        # 第 5 行：安全血魔（低于该值暂停脚本；0 表示不检查该项）
        ttk.Label(form, text="安全血魔：").grid(row=4, column=0, sticky="w", pady=6)
        safe_frame = ttk.Frame(form)
        safe_frame.grid(row=4, column=1, sticky="ew", pady=6)
        safe_digits = (self.root.register(self._validate_safe_value), "%P")
        ttk.Label(safe_frame, text="生命").pack(side="left")
        self.hp_safe_entry = ttk.Entry(safe_frame, width=6, validate="key",
                                       validatecommand=safe_digits)
        self.hp_safe_entry.insert(0, str(runner.HP_SAFE_VALUE))
        self.hp_safe_entry.pack(side="left", padx=(6, 16))
        ttk.Label(safe_frame, text="魔法").pack(side="left")
        self.mp_safe_entry = ttk.Entry(safe_frame, width=6, validate="key",
                                       validatecommand=safe_digits)
        self.mp_safe_entry.insert(0, str(runner.MP_SAFE_VALUE))
        self.mp_safe_entry.pack(side="left", padx=(6, 0))
        ttk.Label(safe_frame, text="（低于该值暂停脚本，0 表示不检查）",
                  foreground="#666666").pack(side="left", padx=(12, 0))

        # 第 6 行：主按钮（开始执行 → 暂停 → 继续）+ 停止按钮
        # 主按钮只负责开始/暂停/继续；停止按钮才真正结束本轮挂机（后台线程收尾后界面复位）
        button_frame = ttk.Frame(form)
        button_frame.grid(row=5, column=0, columnspan=2, pady=(12, 0), sticky="ew")
        button_frame.columnconfigure(0, weight=1)
        self.start_btn = ttk.Button(button_frame, text="开始执行", command=self.on_start_or_pause)
        self.start_btn.grid(row=0, column=0, sticky="ew")
        self.stop_btn = ttk.Button(button_frame, text="停止", width=8,
                                   command=self._stop, state="disabled")
        self.stop_btn.grid(row=0, column=1, sticky="e", padx=(8, 0))

        # 默认是中心点模式：先把路线坐标输入框禁用掉
        self._on_mode_change()

        # 锁定窗口尺寸：坐标文本出现“（上次）”、状态栏战斗次数位数变化时，窗口不再伸缩
        root.update_idletasks()
        root.geometry(f"{root.winfo_reqwidth()}x{root.winfo_reqheight()}")

    # ============ 输入校验 ============

    def _validate_digits(self, proposed):
        """输入框只允许数字（允许短暂为空，点开始执行时才校验是否为正整数）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 3)

    def _validate_safe_value(self, proposed):
        """安全血魔输入框：只允许数字，最多 4 位（0 表示不检查该项）。"""
        return proposed == "" or (proposed.isdigit() and len(proposed) <= 4)

    def _read_nonneg_int(self, entry, field_name):
        """读取非负整数输入框（用于安全值，0 合法）；不合法时弹提示并返回 None。"""
        raw = entry.get().strip()
        if not raw.isdigit():
            messagebox.showerror("输入错误", f"{field_name} 必须是非负整数：{raw or '（为空）'}")
            return None
        return int(raw)

    def _read_positive_int(self, entry, field_name):
        """读取正整数输入框；不合法时弹提示并返回 None。"""
        raw = entry.get().strip()
        if not raw.isdigit() or int(raw) <= 0:
            messagebox.showerror("输入错误", f"{field_name} 必须是正整数：{raw or '（为空）'}")
            return None
        return int(raw)

    def _read_route_points(self):
        """读 A~D 四组路线坐标，返回 [(东, 南), ...]；非法或不足两点时弹提示并返回 None。

        两格都空的组合视为没填、跳过；只填一半或不是正整数则报错。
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
            if not raw_east.isdigit() or int(raw_east) <= 0 \
                    or not raw_south.isdigit() or int(raw_south) <= 0:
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

    def _on_mode_change(self):
        """切换走动模式时，禁掉当前模式用不到的那几项输入，避免“填了却不起作用”。"""
        center_mode = self.mode_var.get() == runner.MODE_CENTER
        center_state = "normal" if center_mode else "disabled"
        for entry in (self.east_entry, self.south_entry):
            entry.config(state=center_state)
        self.range_combo.config(state="readonly" if center_mode else "disabled")
        route_state = "disabled" if center_mode else "normal"
        for east_entry, south_entry in self.route_entries:
            east_entry.config(state=route_state)
            south_entry.config(state=route_state)

    def _set_inputs_enabled(self, enabled):
        """运行期间锁住所有输入项；重新放开时再按当前走动模式禁用用不到的那几项。"""
        self.name_combo.config(state="normal" if enabled else "disabled")
        for entry in (self.east_entry, self.south_entry, self.hp_safe_entry, self.mp_safe_entry):
            entry.config(state="normal" if enabled else "disabled")
        self.range_combo.config(state="readonly" if enabled else "disabled")
        for east_entry, south_entry in self.route_entries:
            east_entry.config(state="normal" if enabled else "disabled")
            south_entry.config(state="normal" if enabled else "disabled")
        if enabled:
            self._on_mode_change()

    # ============ 按钮动作 ============

    def on_start_or_pause(self):
        """第 4 行的主按钮：空闲时开始，运行中暂停，已暂停时继续。"""
        if self.state == "idle":
            self._start()
        elif self.state == "running":
            self._pause()
        elif self.state == "paused":
            self._resume()

    def _start(self):
        name = self.name_combo.get().strip()
        if not name:
            messagebox.showerror("输入错误", "请选择或输入主窗口角色名")
            return
        mode = self.mode_var.get()
        center = None
        route_points = None
        move_range = None
        if mode == runner.MODE_CENTER:
            east = self._read_positive_int(self.east_entry, "中心坐标 东")
            if east is None:
                return
            south = self._read_positive_int(self.south_entry, "中心坐标 南")
            if south is None:
                return
            center = (east, south)
            move_range = int(self.range_combo.get() or runner.RANDOM_MOVE_SIZE)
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

        runner.reset_battle_count()
        runner.reset_current_stage()
        self.stop_event.clear()
        self.pause_event.clear()
        self.completed = False
        self.fail_reason = None
        self.elapsed_base = 0.0
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set(runner.get_stage_label())
        self.start_btn.config(text="暂停", state="normal")
        self.stop_btn.config(state="normal")
        self._set_inputs_enabled(False)

        self.worker = threading.Thread(
            target=self._worker_main,
            args=(name, center, move_range, hp_safe, mp_safe, mode, route_points),
            daemon=True,
        )
        self.worker.start()

    def _pause(self, reason=None):
        """暂停：只置位暂停信号，正在执行的那一次点击会走完，之后不再发新动作。

        :param reason: 暂停原因（自动因血魔不足暂停时显示在状态栏）；None 表示手动暂停
        """
        self.pause_event.set()
        self._freeze_timer()
        self.state = "paused"
        self.state_var.set(f"暂停中（{reason}）" if reason else "暂停中")
        self.start_btn.config(text="继续")

    def _resume(self):
        """继续：清除暂停信号，计时从恢复时刻接着累加。"""
        self.pause_event.clear()
        self.run_start = time.time()
        self.state = "running"
        self.state_var.set(runner.get_stage_label())
        self.start_btn.config(text="暂停")

    def shutdown(self):
        """关闭窗口前调用：置位停止信号，让后台线程尽快退出。"""
        self.stop_event.set()
        self.pause_event.clear()
        self._hpmp_stop.set()

    def _stop(self):
        """停止：置位停止信号并清掉暂停信号（免得后台卡在暂停等待里），等后台线程收尾。

        收尾完成后由 refresh_stats 把界面复位成空闲态、状态栏显示「已停止」。
        """
        self.stop_event.set()
        self.pause_event.clear()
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

    # ============ 后台线程 ============

    def _worker_main(self, name, center, move_range, hp_safe, mp_safe, mode, route_points):
        """后台线程：准备窗口（找窗口/开小地图/读坐标）后按走动模式进入遇敌主循环。"""
        try:
            hwnd, label = runner.prepare_window(name, center, move_range, hp_safe, mp_safe,
                                                mode=mode, route_points=route_points)
        except runner.SetupError as exc:
            self.fail_reason = str(exc)
            return
        except Exception as exc:  # 兜底：准备阶段的意外异常也要报到界面上
            self.fail_reason = f"启动准备失败：{exc}"
            return
        else:
            try:
                runner.fight_loop(hwnd, label, self.stop_event, self.pause_event)
            except Exception as exc:
                self.fail_reason = f"挂机循环异常退出：{exc}"
        finally:
            self.completed = True

    # ============ 角色血魔表 ============

    def _collect_hpmp_windows(self):
        """枚举当前的角色窗口，返回 [(hwnd, 角色名), ...]（最多 HPMP_TABLE_ROWS 个）。

        注意：必须在有消息循环的界面线程调用，后台线程调 EnumWindows/GetWindowText 会死锁。
        """
        windows = []
        for hwnd, title in find_windows_by_title("唯有魔力"):
            if "--" not in title:
                continue
            name = title.rsplit("--", 1)[-1].strip()
            if name and len(windows) < HPMP_TABLE_ROWS:
                windows.append((hwnd, name))
        return windows

    def _start_hpmp_monitor(self):
        """启动后台线程定期读各角色窗口的血魔（界面线程只负责显示，避免卡界面）。"""
        self._hpmp_thread = threading.Thread(target=self._hpmp_loop, daemon=True)
        self._hpmp_thread.start()

    def _hpmp_loop(self):
        """后台读值循环：每 HPMP_READ_INTERVAL 秒刷新一次快照。"""
        while not self._hpmp_stop.is_set():
            try:
                self._read_hpmp_snapshot()
            except Exception:          # 读失败不影响界面，下一轮再读
                pass
            self._hpmp_stop.wait(HPMP_READ_INTERVAL)

    def _read_hpmp_snapshot(self):
        """读一遍已知角色窗口的血魔：按各自画面状态选坐标，结果整体替换快照。

        等待->战斗、战斗->结算这两次切换时游戏会闪一帧黑屏，这一帧的血魔/坐标都读不到。
        这种过渡帧不覆盖上一条好值、也不往界面上报错，只在后台日志里记一条，
        避免表格里的数字在真实值和错误提示之间来回跳。
        """
        snapshot = {}
        failed = []
        ok = []
        for hwnd, name in list(self.hpmp_windows):
            # 只判定画面状态、不写全局状态（那是主循环的状态栏在用）
            stage = runner.detect_stage(hwnd, update_state=False)
            cur_hp, max_hp, cur_mp, max_mp = runner.read_hp_mp(hwnd, stage)
            if max_hp == 0 and max_mp == 0:
                # 这一帧读不到（多半是黑屏过渡帧）：沿用上次的好值，没有历史就留空
                failed.append(name)
                snapshot[hwnd] = self.hpmp_snapshot.get(hwnd, (name, 0, 0, 0, 0))
            else:
                ok.append(name)
                snapshot[hwnd] = (name, cur_hp, max_hp, cur_mp, max_mp)
        self.hpmp_snapshot = snapshot

        # 只在“开始读不到 / 重新读到”这两个转折点各记一条后台日志，中间不刷屏
        prev_failed = set(self._hpmp_failing_names)
        cur_failed = set(failed)
        started = cur_failed - prev_failed
        ended = prev_failed - cur_failed
        if started:
            runner.log(f"[血魔] {'、'.join(sorted(started))} 本次读不到血魔（多为画面切换黑屏帧），"
                       f"表格沿用上次数值", color="yellow")
        if ended:
            runner.log(f"[血魔] {'、'.join(sorted(ended))} 血魔读取恢复正常", color="green")
        self._hpmp_failing_names = failed

    def refresh_hpmp_table(self):
        """把最新快照刷到血魔表：显示 当前/最大，生命绿色、魔法蓝色。

        读不到时表格不显示任何错误字样，没读到过的格子留短横线，读到过的沿用上次数值。
        """
        snapshot = self.hpmp_snapshot
        rows = [snapshot[hwnd] for hwnd in sorted(snapshot, key=lambda h: snapshot[h][0])]
        for index, (name_lbl, hp_lbl, mp_lbl) in enumerate(self.hpmp_cells):
            if index < len(rows):
                name, cur_hp, max_hp, cur_mp, max_mp = rows[index]
                hp_text = f"{cur_hp}/{max_hp}" if max_hp else "—"
                mp_text = f"{cur_mp}/{max_mp}" if max_mp else "—"
                name_lbl.config(text=name)
                hp_lbl.config(text=hp_text)
                mp_lbl.config(text=mp_text)
            else:
                # 空行：清掉上一个窗口留下的内容
                name_lbl.config(text="")
                hp_lbl.config(text="")
                mp_lbl.config(text="")

    def find_low_hpmp(self):
        """找出第一个生命或魔法低于安全值的角色，返回说明文字；都安全时返回 None。

        安全值取 runner.HP_SAFE_VALUE / MP_SAFE_VALUE（界面「安全血魔」里配的），
        某一帧没读到（最大值为 0）的角色跳过，避免误判。
        """
        hp_safe = runner.HP_SAFE_VALUE
        mp_safe = runner.MP_SAFE_VALUE
        for hwnd, (name, cur_hp, max_hp, cur_mp, max_mp) in self.hpmp_snapshot.items():
            if max_hp == 0 and max_mp == 0:
                continue
            if hp_safe > 0 and max_hp and cur_hp < hp_safe:
                return f"{name} 生命 {cur_hp}/{max_hp}"
            if mp_safe > 0 and max_mp and cur_mp < mp_safe:
                return f"{name} 魔法 {cur_mp}/{max_mp}"
        return None

    # ============ 当前坐标（中心坐标右边的实时显示） ============

    def _main_window_hwnd(self):
        """按下拉里选的角色名找主窗口句柄；没开对应窗口时返回 None。"""
        name = self.name_combo.get().strip()
        if not name:
            return None
        for hwnd, title in find_windows_by_title("唯有魔力"):
            if "--" in title and title.rsplit("--", 1)[-1].strip() == name:
                return hwnd
        return None

    def refresh_current_coord(self):
        """把主窗口的当前坐标刷到界面上。

        战斗中和结算画面里游戏本来就不显示坐标面板，这两个阶段直接不去读，
        界面保留进入战斗前的读数（人物在战斗里也不会移动），也不写日志、不累计失败次数。

        等待画面偶尔会因为切换黑屏或被面板挡住读不到：次数少时界面保持原样不动，
        连续读不到（确实被挡住）才标“上次”，避免数字每秒在“--”“（上次）”之间跳。
        换角色则重新算，不沿用别人的坐标。
        """
        name = self.name_combo.get().strip()
        hwnd = self._main_window_hwnd()

        if hwnd is not None:
            stage = runner.detect_stage(hwnd, update_state=False)
            if stage in (runner.STAGE_BATTLE, runner.STAGE_SETTLEMENT):
                # 这两种画面没有坐标面板，不必读（也避免黑屏帧被当成“读失败”）
                self._coord_fail_count = 0
                return

        loc = runner.read_location(hwnd) if hwnd is not None else None
        if loc is not None:
            if self._coord_fail_count >= COORD_STALE_AFTER:
                runner.log(f"[坐标] {name} 坐标读取恢复正常：东 {loc[0]} 南 {loc[1]}", color="green")
            self._coord_fail_count = 0
            self._last_coord = (name, loc[0], loc[1])
            self.cur_coord_var.set(f"东 {loc[0]}  南 {loc[1]}")
            return

        if self._last_coord is not None and self._last_coord[0] == name:
            self._coord_fail_count += 1
            if self._coord_fail_count == COORD_STALE_AFTER:
                runner.log(f"[坐标] {name} 连续 {COORD_STALE_AFTER} 次读不到坐标（多为画面切换黑屏帧"
                           f"或被面板挡住），界面先显示上次读数", color="yellow")
            if self._coord_fail_count >= COORD_STALE_AFTER:
                self.cur_coord_var.set(f"东 {self._last_coord[1]}  南 {self._last_coord[2]}（上次）")
            # 次数不够时什么都不改，界面保留上一次的正常读数
            return

        # 还没有任何历史读数（刚启动或刚换角色）：留空占位
        self._coord_fail_count = 0
        self.cur_coord_var.set("东 --  南 --")

    # ============ 状态栏轮询（界面线程） ============

    def refresh_stats(self):
        elapsed = self.elapsed_base
        if self.run_start is not None:
            elapsed += time.time() - self.run_start
        self.time_var.set(format_duration(elapsed))
        self.battle_var.set(f"{runner.battle_count}次")

        # 角色血魔表：先在界面线程刷新窗口列表（EnumWindows 必须在有消息循环的线程调），
        # 再把后台线程读到的最新数值刷到表格上
        self.hpmp_windows = self._collect_hpmp_windows()
        self.refresh_hpmp_table()

        # 任一角色生命或魔法低于安全值：自动暂停脚本（不是停止），处理后点「继续」即可接着挂机
        if self.state == "running":
            low_reason = self.find_low_hpmp()
            if low_reason is not None:
                runner.log(f"[界面] 血魔低于安全值，暂停脚本：{low_reason}", color="yellow")
                self._pause(reason=low_reason)

        # 中心坐标右边：显示所选主窗口的当前坐标
        self.refresh_current_coord()

        # 运行中：状态栏跟随后台实际画面阶段（等待中 / 战斗中 / 结算中）
        if self.state == "running":
            self.state_var.set(runner.get_stage_label())

        # 后台线程已结束（点停止按钮、点关闭窗口，或出错退出）：界面复位成空闲态
        if self.completed:
            self.completed = False
            self._freeze_timer()
            self.state = "idle"
            self.state_var.set("已停止")
            self.start_btn.config(text="开始执行", state="normal")
            self.stop_btn.config(state="disabled")
            self._set_inputs_enabled(True)
            self.worker = None

        # 失败原因在界面线程弹窗，后台线程不直接碰 tk 对话框
        if self.fail_reason is not None:
            reason = self.fail_reason
            self.fail_reason = None
            messagebox.showerror("脚本未能启动", reason)

        self.root.after(STATUS_REFRESH_MS, self.refresh_stats)


def main():
    """弹出启动界面并进入 tk 主循环。"""
    root = tk.Tk()
    app = WalkFightApp(root)
    root.protocol("WM_DELETE_WINDOW", lambda: (app.shutdown(), root.destroy()))
    app.refresh_stats()
    root.mainloop()


if __name__ == "__main__":
    main()
