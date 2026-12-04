"""全局主按钮快捷键：不管焦点在游戏窗口还是别的地方，按下 Ctrl+Z 就等于点了一次主按钮
（未开始→开始执行，运行中→暂停，暂停中→继续）。

实现用 WH_KEYBOARD_LL 低级键盘钩子「只观察、不拦截」：回调里照样 CallNextHookEx，
所以 Ctrl+Z 在别的程序里原来干什么（撤销）照旧有效，我们只是顺手判断一下是不是它。
不用 RegisterHotKey，是因为它会把 Ctrl+Z 从所有程序手里抢走，整机撤销全废。

注意：如果游戏是「以管理员身份运行」而本程序不是，Windows 的 UIPI 会挡掉
发往高权限进程的按键，钩子收不到。所以界面上另加了一个 Tk 绑定兜底
（自己窗口有焦点时一定生效），装钩子失败也会把原因写回 error 供界面提示。
"""

import ctypes
import ctypes.wintypes as wt
import threading

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_QUIT = 0x0012
VK_CONTROL, VK_LCONTROL, VK_RCONTROL = 0x11, 0xA2, 0xA3
VK_Z = 0x5A

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 64 位下句柄是 8 字节：不声明 restype 会被截成 32 位，钩子装不上
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wt.DWORD]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), ctypes.c_void_p, wt.UINT, wt.UINT]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]

HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class PauseHotkey(threading.Thread):
    """在独立线程里装键盘钩子，命中 Ctrl+Z 就调一次 on_hotkey（回调在钩子线程里，别做重活）。"""

    def __init__(self, on_hotkey=None, vk=VK_Z):
        super().__init__(name="暂停快捷键监听", daemon=True)
        self.on_hotkey = on_hotkey
        self.vk = vk
        self.ready = threading.Event()     # 钩子已装好（或已确认装不上）
        self.error = ""                    # 装不上时的原因
        self._thread_id = 0
        self._hook = None
        self._proc = None                  # 必须留住引用，被回收钩子就失效
        self._ctrl_down = False
        self._key_down = False
        self._stopping = threading.Event()

    def run(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self._proc = HOOKPROC(self._on_key)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
        if not self._hook:
            self.error = f"安装键盘钩子失败（错误码 {ctypes.get_last_error()}），快捷键只在界面窗口有焦点时生效"
            self.ready.set()
            return
        self.ready.set()
        msg = wt.MSG()
        while not self._stopping.is_set():
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret in (0, -1):
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None

    def stop(self):
        """卸载钩子并结束监听线程。"""
        self._stopping.set()
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)

    def _on_key(self, n_code, w_param, l_param):
        """钩子回调：只认 Ctrl 按下时的 Z 键按下，按住不放只算一次；一律放行给别的程序。"""
        if n_code >= 0:
            try:
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(info.vkCode)
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL):
                        self._ctrl_down = True
                    elif vk == self.vk and not self._key_down:
                        self._key_down = True
                        if self._ctrl_down and self.on_hotkey is not None:
                            self.on_hotkey()
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    if vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL):
                        self._ctrl_down = False
                    elif vk == self.vk:
                        self._key_down = False
            except Exception:            # 钩子回调里绝不能抛，抛了就断链
                pass
        return user32.CallNextHookEx(None, n_code, w_param, l_param)
