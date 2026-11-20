import ctypes
import threading
import time
from ctypes import wintypes

import mss
import numpy as np
import win32com.client
import win32con
import win32gui

try:
    import pythoncom
except ImportError:     # 没有 pywin32 完整组件时退化为纯 keybd_event
    pythoncom = None

user32 = ctypes.windll.user32

# 模拟 ALT 键按下的键码与“松开”事件标志
_VK_MENU = 0x12
_KEYEVENTF_KEYUP = 0x0002

# 激活窗口最多重试几次（每次做一次 ALT 抖动后再前置）
_ACTIVATE_RETRIES = 3
_ACTIVATE_RETRY_DELAY = 0.2


def find_windows_by_title(keyword):
    """查找所有标题包含 keyword 的窗口，返回 [(hwnd, title), ...]。"""
    hwnd_list = []

    def callback(hwnd, extra):
        title = win32gui.GetWindowText(hwnd)
        if keyword in title:
            hwnd_list.append((hwnd, title))
        return True

    win32gui.EnumWindows(callback, None)
    return hwnd_list


def find_first_window(keyword):
    """返回标题包含 keyword 的第一个窗口句柄；未找到时返回 None。"""
    windows = find_windows_by_title(keyword)
    return windows[0][0] if windows else None


# ============ 游戏客户端窗口识别 ============
# 只按标题子串找窗口会被“同名”窗口坑到：浏览器标签/贴吧页面标题里也可能出现角色名
# （实测 Edge 标题“青叶摩卡（青葉モカ）生日快乐…”、登录器 “GDI+ Window (唯有魔力登录器.exe)”），
# 而血蓝是按窗口矩形做屏幕截图读的，一旦选到浏览器窗口就永远是 0/0。
# 这里改成“类名 + 标题 --名字 + 未最小化 + 尺寸合理”三重校验，避免抓错窗口。
GAME_CLASS_NAME = "唯有魔力"          # 游戏客户端窗口类名（实测即该名字）
GAME_MIN_WIDTH, GAME_MIN_HEIGHT = 500, 400
GAME_MAX_WIDTH, GAME_MAX_HEIGHT = 1200, 900


def _split_title_name(title):
    """把“唯有魔力   [怀旧区 V]--青葉モカ”拆出角色名；格式不对返回 None。"""
    if "--" not in title:
        return None
    return title.rsplit("--", 1)[1].strip()


def _size_ok(hwnd):
    """窗口尺寸是否落在游戏客户端的常见范围内。"""
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    except Exception:
        return False
    width, height = right - left, bottom - top
    return (GAME_MIN_WIDTH <= width <= GAME_MAX_WIDTH
            and GAME_MIN_HEIGHT <= height <= GAME_MAX_HEIGHT)


def _is_game_window(hwnd, name=None, strict=True):
    """判断窗口是不是游戏客户端窗口。

    :param name: 角色名；None 表示只校验是不是游戏客户端
    :param strict: True 时还要求窗口类名是 GAME_CLASS_NAME（游戏改版后类名变化时用 False 兜底）
    """
    try:
        if win32gui.IsIconic(hwnd):
            return False
        if strict and win32gui.GetClassName(hwnd) != GAME_CLASS_NAME:
            return False
        title = win32gui.GetWindowText(hwnd)
        if name is None:
            if not title.startswith(GAME_CLASS_NAME):
                return False
        elif _split_title_name(title) != name:
            return False
        return _size_ok(hwnd)
    except Exception:
        return False


def find_game_window(name):
    """按角色名找对应的游戏客户端窗口（排除浏览器同名窗口/登录器/最小化窗口）。

    :return: 窗口句柄；没找到返回 None
    """
    for strict in (True, False):
        found = []

        def callback(hwnd, extra):
            if _is_game_window(hwnd, name, strict):
                found.append(hwnd)
            return True

        win32gui.EnumWindows(callback, None)
        if found:
            return found[0]
    return None


def find_game_windows():
    """列出所有游戏客户端窗口，返回 [(hwnd, 角色名), ...]（按枚举顺序）。"""
    for strict in (True, False):
        found = []

        def callback(hwnd, extra):
            if _is_game_window(hwnd, None, strict):
                found.append((hwnd, _split_title_name(win32gui.GetWindowText(hwnd)) or ""))
            return True

        win32gui.EnumWindows(callback, None)
        if found:
            return found
    return []


def get_window_rect(hwnd):
    """返回窗口矩形 (left, top, right, bottom)。"""
    return win32gui.GetWindowRect(hwnd)


def to_absolute(rect, rel):
    """窗口相对坐标 (rel_x, rel_y) 换算为屏幕绝对坐标 (abs_x, abs_y)。"""
    left, top, _, _ = rect
    rel_x, rel_y = rel
    return left + rel_x, top + rel_y


def point_belongs_to_window(hwnd, abs_x, abs_y) -> bool:
    """判断屏幕绝对坐标处的一次点击会不会落到该窗口上。

    点击是按屏幕坐标发出的，窗口被别的程序盖住时点下去会打到别人身上；
    这里用 WindowFromPoint 取该点最内层窗口，再归到顶层窗口和 hwnd 比较。
    """
    point = wintypes.POINT(int(abs_x), int(abs_y))
    hwnd_at = user32.WindowFromPoint(point)
    if not hwnd_at:
        return False
    if hwnd_at == hwnd:
        return True
    root_at = user32.GetAncestor(hwnd_at, 2)   # GA_ROOT：归到顶层窗口
    return bool(root_at) and root_at == hwnd


def get_window_pixel(hwnd, rel_x, rel_y):
    """读取窗口内相对坐标 (rel_x, rel_y) 处像素的 RGB 颜色。"""
    if not win32gui.IsWindow(hwnd):
        print("【错误】hwnd 无效，不是有效窗口")
        return None

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    abs_x = left + rel_x
    abs_y = top + rel_y

    with mss.MSS() as sct:
        monitor = {"top": abs_y, "left": abs_x, "width": 1, "height": 1}
        img = sct.grab(monitor)
        r, g, b = img.pixel(0, 0)
        return (r, g, b)


def grab_region_rgb(hwnd, region):
    """截取窗口相对区域，返回 RGB 顺序的 numpy 数组，形状 (height, width, 3)。"""
    left, top, _, _ = win32gui.GetWindowRect(hwnd)
    abs_x = left + region["left"]
    abs_y = top + region["top"]
    width = region["right"] - region["left"]
    height = region["bottom"] - region["top"]

    with mss.MSS() as sct:
        sct_img = sct.grab({"top": abs_y, "left": abs_x, "width": width, "height": height})
    arr = np.array(sct_img)[:, :, :3][..., ::-1]  # BGRA -> RGB
    return arr


_shell_cache = threading.local()


def _get_wscript_shell():
    """取当前线程的 WScript.Shell 对象（COM 对象按线程缓存，避免每次重新创建）。

    从后台线程调用时 COM 还没在本线程初始化会报「尚未调用 CoInitialize (-2147221008)」，
    这里先补 pythoncom.CoInitialize() 再重试；都失败返回 None（调用方退化为 keybd_event）。
    """
    shell = getattr(_shell_cache, "shell", None)
    if shell is not None:
        return shell
    try:
        shell = win32com.client.Dispatch("WScript.Shell")
    except Exception:
        shell = None
        if pythoncom is not None:
            try:
                pythoncom.CoInitialize()        # 可重复调用，已初始化时无副作用
                shell = win32com.client.Dispatch("WScript.Shell")
            except Exception:
                shell = None
    if shell is not None:
        _shell_cache.shell = shell
    return shell


def _send_alt_key():
    """发一次 ALT 按下/松开，让 SetForegroundWindow 免于前台锁定。

    优先走 win32com 的 SendKeys（与原实现完全一致），拿不到 COM 对象时退化为 keybd_event 直接按键。
    """
    shell = _get_wscript_shell()
    if shell is not None:
        try:
            shell.SendKeys("%")
            return
        except Exception:
            pass
    user32.keybd_event(_VK_MENU, 0, 0, 0)
    user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)


def activate_window(hwnd):
    """激活并前置指定窗口，绕过 Windows 的前台锁定限制；成功返回 True。

    先用 ALT 抖动打破前台锁定再 SetForegroundWindow，最多重试 _ACTIVATE_RETRIES 次，
    并用 GetForegroundWindow() 确认真的切到前台了（原先不校验，失败也静默）。
    """
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNORMAL)

    for _ in range(_ACTIVATE_RETRIES):
        _send_alt_key()
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(_ACTIVATE_RETRY_DELAY)
        if win32gui.GetForegroundWindow() == hwnd:
            return True
    return False
