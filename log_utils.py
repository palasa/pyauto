import os
import re
import sys
import tempfile
import threading
from datetime import datetime

# 日志颜色 ANSI 码
LOG_COLORS = {
    "white": "\033[97m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "red": "\033[91m",
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# 日志目录：优先脚本所在目录下的 ./logs；该目录不可写时回退到临时目录
_PRIMARY_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
_FALLBACK_LOG_DIR = os.path.join(tempfile.gettempdir(), "auto_heal_logs")
# 每天一个日志文件：logs/2026_12_04.txt
_LOG_SUFFIX = ".txt"


class _StdoutTee:
    """把标准输出同时写往控制台和按天切分的日志文件。"""

    def __init__(self, original):
        self._original = original
        self._lock = threading.Lock()
        self._date = None
        self._file = None
        self._log_dir = None
        self._warned = False

    def _resolve_log_dir(self):
        """挑选一个可写的日志目录，记录后复用。"""
        if self._log_dir is not None:
            return self._log_dir
        for candidate in (_PRIMARY_LOG_DIR, _FALLBACK_LOG_DIR):
            try:
                os.makedirs(candidate, exist_ok=True)
                probe = os.path.join(candidate, ".write_probe")
                with open(probe, "w", encoding="utf-8") as f:
                    f.write("")
                os.remove(probe)
                self._log_dir = candidate
                break
            except OSError:
                continue
        return self._log_dir

    def _open_today(self):
        """按当天日期打开日志文件；跨天时关闭旧文件并新建当日文件。"""
        today = datetime.now().strftime("%Y_%m_%d")
        if self._file is not None and today == self._date:
            return
        if self._file is not None:
            self._file.close()
            self._file = None
        log_dir = self._resolve_log_dir()
        if log_dir is None:
            return
        path = os.path.join(log_dir, f"{today}{_LOG_SUFFIX}")
        self._file = open(path, "a", encoding="utf-8")
        self._date = today

    def write(self, text):
        self._original.write(text)
        stripped = _ANSI_RE.sub("", text)
        if not stripped:
            return
        try:
            with self._lock:
                self._open_today()
                if self._file is not None:
                    self._file.write(stripped)
                    self._file.flush()
        except OSError:
            if not self._warned:
                self._warned = True
                self._original.write("[日志] 文件写入失败，后续仅输出到控制台\n")
                self._original.flush()

    def flush(self):
        self._original.flush()
        with self._lock:
            if self._file is not None:
                self._file.flush()

    def isatty(self):
        return getattr(self._original, "isatty", lambda: False)()


def _install_tee():
    if not isinstance(sys.stdout, _StdoutTee):
        sys.stdout = _StdoutTee(sys.stdout)


_install_tee()


def log(message, color="white"):
    """带时间戳的统一日志打印。

    :param message: 日志内容
    :param color: 日志颜色，可选 "white"（默认）/ "green" / "yellow" / "red"
    """
    time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    color_code = LOG_COLORS.get(color, "")
    print(f"{color_code}[{time_str}]{message}\033[0m")
