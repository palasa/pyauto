"""get_monsters 的拖拽小界面：把 642x507 的游戏截图拖进窗口，自动裁出怪物区域。

窗口固定 320x240。三种给图方式任选：
  · 从资源管理器/截图工具把图片文件拖进窗口（需要 tkdnd，工程里已自带 vendor 副本）
  · 复制图片（或复制图片文件）后在窗口里按 Ctrl+V
  · 点一下拖放区，用文件选择框选图

拿到图就调用 get_monsters.crop_monster 裁出 4 块怪物区域（每块含两端像素、98x128），
生成 4 张时间戳命名的 PNG（__1 ~ __4），统一存到 C:\\pytest\\images\\monsters，并在窗口里显示结果。
"""

import os
import sys
import time
import tkinter as tk
from tkinter import filedialog

from PIL import Image, ImageGrab

import get_monsters

WINDOW_W, WINDOW_H = 320, 240
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp")
EXPECTED_SIZE = (642, 507)
HERE = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(HERE, "vendor")
OUTPUT_DIR = os.path.join(HERE, "images", "monsters")


def _load_dnd():
    """优先用已安装的 tkinterdnd2，没有就用工程里自带的 vendor 副本。"""
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
        return DND_FILES, TkinterDnD
    except Exception:
        pass
    if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
        sys.path.insert(0, VENDOR_DIR)
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
        return DND_FILES, TkinterDnD
    except Exception:
        return None, None


DND_FILES, TkinterDnD = _load_dnd()
HAS_DND = TkinterDnD is not None


def is_elevated():
    """是否以管理员身份运行。提权窗口会被 Windows 拦住外部拖放（拖上去显示禁止标识）。"""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


ELEVATED = is_elevated()


def output_dir():
    """裁好的图统一存到 C:\\pytest\\images\\monsters，建不出来就退回临时目录。"""
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        return OUTPUT_DIR
    except Exception:
        temp = os.path.join(os.environ.get("TEMP", "."), "monsters")
        os.makedirs(temp, exist_ok=True)
        return temp


class DropWindow:
    """320x240 的取图窗口：拖入 / 粘贴 / 点选 都能拿到图片。"""

    def __init__(self, root):
        self.root = root
        root.title("怪物截图裁切")
        root.geometry(f"{WINDOW_W}x{WINDOW_H}")
        root.resizable(False, False)

        if HAS_DND:
            hint = "把 642x507 的游戏截图\n拖到这里\n拖不动就复制图片后按 Ctrl+V"
        else:
            hint = "把 642x507 的游戏截图拖到这里\n（拖拽库不可用）\n复制图片后按 Ctrl+V，或点这里选图"
        if ELEVATED:
            hint = ("本窗口以管理员身份运行，\nWindows 会拦住外部拖放\n"
                    "复制图片后按 Ctrl+V，或点这里选图")
        self.zone = tk.Label(
            root, text=hint, justify="center", bg="#eef3fb", fg="#33415c",
            bd=2, relief="groove", wraplength=284,
        )
        self.zone.pack(fill="both", expand=True, padx=10, pady=(10, 6))

        self.status = tk.Label(
            root, text="从截图裁出 4 张 98x128 的怪物图，输出到 images\\monsters",
            anchor="w", justify="left", fg="#666666", wraplength=296,
        )
        self.status.pack(fill="x", padx=12, pady=(0, 10))

        self._install_input()

    # ============ 取图入口 ============

    def _install_input(self):
        """整个窗口接受拖放；另外始终支持 Ctrl+V 粘贴，还可以点/双击选图。"""
        if HAS_DND:
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind("<<Drop>>", self._on_drop)
            self.root.dnd_bind("<<DragEnter>>", lambda event: self.zone.config(bg="#dbe8fb"))
            self.root.dnd_bind("<<DragLeave>>", lambda event: self.zone.config(bg="#eef3fb"))
        if not HAS_DND or ELEVATED:      # 这两种情况下拖放一定用不了，点一下直接选图
            self.zone.bind("<Button-1>", lambda event: self._ask_file())
        else:                            # 拖放可用时，双击也能选图，单点不会弹框
            self.zone.bind("<Double-Button-1>", lambda event: self._ask_file())
        self.root.bind_all("<Control-v>", self._on_paste)
        self.root.bind_all("<Control-V>", self._on_paste)

    def _on_drop(self, event):
        """TkDND 拖放回调：event.data 里是文件列表（含空格的路径被 { } 包起来）。"""
        try:
            paths = [str(p) for p in self.root.tk.splitlist(event.data)]
        except Exception:
            paths = [event.data]
        self.handle_drop(paths)
        return event.action            # 告诉系统这是“复制”语义

    def _on_paste(self, event=None):
        """Ctrl+V：剪贴板里是图片位图或图片文件都接。"""
        try:
            data = ImageGrab.grabclipboard()
        except Exception as exc:
            self._report(False, "读剪贴板失败", str(exc))
            return "break"

        if not data:
            self._report(False, "剪贴板里没有图片", "先复制游戏截图，再按 Ctrl+V")
            return "break"

        if isinstance(data, list):     # 复制的是一批文件
            paths = [str(p) for p in data if str(p).lower().endswith(IMAGE_EXTS)]
            if not paths:
                self._report(False, "剪贴板里不是图片文件", str(data)[:120])
                return "break"
            self.handle_img_path(paths[0], output_dir())
            return "break"

        # 剪贴板里是位图：先落到临时文件，再走同一套裁剪逻辑
        clip_dir = os.path.join(os.environ.get("TEMP", "."), "get_monsters_clip")
        os.makedirs(clip_dir, exist_ok=True)
        clip_path = os.path.join(
            clip_dir, "clip_%s_%03d.png" % (time.strftime("%Y%m%d_%H%M%S"), int(time.time() * 1000) % 1000)
        )
        try:
            data.save(clip_path)
        except Exception as exc:
            self._report(False, "剪贴板图片保存失败", str(exc))
            return "break"
        self.handle_img_path(clip_path, output_dir())
        return "break"

    def _ask_file(self):
        path = filedialog.askopenfilename(
            title="选择游戏截图",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp"), ("所有文件", "*.*")],
        )
        if path:
            self.handle_drop([path])

    # ============ 收到图之后的处理 ============

    def handle_drop(self, paths):
        """拖入的文件：只认图片，多选时取第一张。"""
        if not paths:
            self._report(False, "没有拿到文件", "请拖入一张图片文件")
            return
        path = paths[0]
        if not os.path.isfile(path):
            self._report(False, "拖进来的不是文件", f"收到：{path}")
            return
        if os.path.splitext(path)[1].lower() not in IMAGE_EXTS:
            self._report(False, "不是图片文件", f"{os.path.basename(path)} 不是 PNG/JPG 图片")
            return
        self.handle_img_path(path, output_dir())

    def handle_img_path(self, path, out_dir):
        """真正裁图：目录用 out_dir，尺寸不符时在窗口里提示一句（照裁不误）。"""
        try:
            with Image.open(path) as img:
                size = img.size
        except Exception as exc:
            self._report(False, "图片打不开", str(exc))
            return
        try:
            out_paths = get_monsters.crop_monster(path, out_dir)
        except Exception as exc:
            self._report(False, "裁图失败", str(exc))
            return

        note = "" if size == EXPECTED_SIZE else f"（原图 {size[0]}x{size[1]}，非 {EXPECTED_SIZE[0]}x{EXPECTED_SIZE[1]}）"
        first = os.path.basename(out_paths[0])
        stem = first.split("__")[0] if "__" in first else os.path.splitext(first)[0]
        self._report(True,
                     f"已生成 {len(out_paths)} 张 98x128 的 PNG\n可继续拖入 / Ctrl+V 下一张",
                     f"{stem}__1 ~ __{len(out_paths)}{note}\n{os.path.dirname(out_paths[0])}")

    def _report(self, ok, zone_text, status_text):
        self.zone.config(text=zone_text, fg="#0a7d32" if ok else "#b00020", bg="#eef3fb")
        self.status.config(text=status_text, fg="#666666" if ok else "#b00020")

    def close(self):
        self.root.destroy()


def make_root():
    """有 tkdnd 就用带拖放能力的根窗口，否则用普通 Tk 根窗口。"""
    dnd = TkinterDnD            # 先落到局部变量，类型收窄对静态检查更友好
    if dnd is not None:
        return dnd.Tk()
    return tk.Tk()


def main():
    print(f"解释器：{sys.executable}")
    print("Tk 版本：%s；拖拽支持：%s；管理员身份：%s" % (
        tk.TkVersion,
        "tkinterdnd2 可用" if HAS_DND else "不可用（用 Ctrl+V 或点选）",
        "是（外部拖放会被系统拦住）" if ELEVATED else "否",
    ))
    root = make_root()
    app = DropWindow(root)
    root.protocol("WM_DELETE_WINDOW", app.close)
    root.mainloop()


if __name__ == "__main__":
    sys.exit(main())
