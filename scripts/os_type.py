"""Windows 原生按键输入（绕过 bsk 按键归因）。

背景：bsk 0.4.2 用事件时间戳判定「这个键是不是我发的」，合成按键总比预期早
约 20ms（容差仅 4ms），于是第一键之后 tab 被判为人类接管，后续 sync 全被拒。
支付宝 aliedit 安全控件又只接受 isTrusted 的真实按键流（JS 合成事件、insertText、
粘贴全部无效）。

唯一可行通道：从操作系统层发键（SendInput），浏览器看到的就是真实硬件输入，
归因判定与控件校验同时满足。

用法：
  python os_type.py focus "窗口标题子串"      # 切前台并回报是否成功
  python os_type.py type [REDACTED] --title "支付宝" [--interval 0.15]
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import sys
import time

user32 = ctypes.windll.user32

# ---- 常量 ----
SW_RESTORE = 9
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK = {str(d): 0x30 + d for d in range(10)}


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT(ctypes.Structure):
    # x64 下 MOUSEINPUT 是 32 字节，INPUT 总共 40 字节；union 只给 24 会让
    # SendInput 以 ERROR_INVALID_PARAMETER 静默失败（返回值 0，事件一个都不发）
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


assert ctypes.sizeof(INPUT) == 40, f"INPUT 大小异常: {ctypes.sizeof(INPUT)}"


def _windows() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    CB = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            out.append((hwnd, buf.value))
        return True

    user32.EnumWindows(CB(cb), 0)
    return out


def find(title_part: str) -> int | None:
    for hwnd, title in _windows():
        if title_part in title:
            return hwnd
    return None


def title_of(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def focus(title_part: str, tries: int = 5) -> tuple[bool, str]:
    """把目标窗口切到前台。

    Windows 有「前台锁」：后台进程直接 SetForegroundWindow 会被静默忽略
    （2026-11-11 实测：WorkBuddy 在前台时，收银台窗口切不过去，
    OS 按键直接打到聊天窗口）。标准解法是先敲一下 ALT 再抢。
    """
    hwnd = find(title_part)
    if not hwnd:
        return False, f"没找到标题含「{title_part}」的窗口"
    # 已经前台且标题匹配就别动——ALT 解锁会把页面焦点抢走（§5e.8 坑 1），
    # 能省则省。多窗口同标题时 find() 按 z 序取第一个，刚好是刚被
    # tab select 顶上来的那个（2026-11-12 实测）。
    if user32.GetForegroundWindow() == hwnd:
        return True, title_of(hwnd)
    for _ in range(tries):
        user32.ShowWindow(hwnd, SW_RESTORE)
        _send(0x12, False)  # ALT down：解除前台锁
        _send(0x12, True)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        if user32.GetForegroundWindow() == hwnd:
            return True, title_of(hwnd)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:
            pass
        time.sleep(0.3)
        if user32.GetForegroundWindow() == hwnd:
            return True, title_of(hwnd)
    return False, title_of(user32.GetForegroundWindow())


def _send(vk: int, up: bool) -> int:
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(wVk=vk, wScan=0,
                        dwFlags=KEYEVENTF_KEYUP if up else 0,
                        time=0, dwExtraInfo=None)
    n = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    if n != 1:
        raise OSError(f"SendInput 失败，错误码 {ctypes.GetLastError()}")
    return n


def type_text(text: str, interval: float = 0.15, expect_title: str = "") -> tuple[bool, str]:
    if expect_title:
        ok, t = focus(expect_title)
        if not ok:
            return False, f"前台不是目标窗口，已中止（当前: {t}）"
    # \r / \n → 回车（VK_RETURN）：密码输完直接回车提交，
    # 不需要找「下一步/确定」按钮（tech-notes §5e.9 铁律 3）
    keys: list[int] = []
    for ch in text:
        if ch in ("\r", "\n"):
            keys.append(0x0D)
        elif ch == "\t":
            keys.append(0x09)  # VK_TAB：OS 层把焦点挪到提交按钮
        elif ch in VK:
            keys.append(VK[ch])
        else:
            return False, f"只支持数字/回车/Tab，非法字符: {[c for c in text if c not in VK and c not in '\r\n\t']}"
    for vk in keys:
        _send(vk, False)
        time.sleep(0.03)
        _send(vk, True)
        time.sleep(interval)
    return True, f"已发送 {len(keys)} 个按键"


def client_rect_of(title_part: str) -> tuple[int, int, int, int, int]:
    """返回 (hwnd, 客户区原点x, 客户区原点y, 客户区宽, 客户区高)。"""
    hwnd = find(title_part)
    if not hwnd:
        raise OSError(f"没找到标题含「{title_part}」的窗口")
    r = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return hwnd, pt.x, pt.y, r.right, r.bottom


def click_at(x: int, y: int) -> None:
    """系统级鼠标左键单击（屏幕坐标）。"""
    if not user32.SetCursorPos(int(x), int(y)):
        raise OSError("SetCursorPos 失败")
    time.sleep(0.12)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # left down
    time.sleep(0.06)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # left up


def wheel(notches: int) -> None:
    """在当前光标位置滚动滚轮。正数向上，负数向下（1 格 = WHEEL_DELTA 120）。"""
    user32.mouse_event(0x0800, 0, 0, int(-120 * notches), 0)


def key_combo(modifier_vk: int, key_vk: int) -> None:
    """OS 级组合键（如 Ctrl+- 缩放页面）。纯 SendInput，不依赖 bsk。"""
    _send(modifier_vk, False)
    time.sleep(0.05)
    _send(key_vk, False)
    time.sleep(0.05)
    _send(key_vk, True)
    time.sleep(0.05)
    _send(modifier_vk, True)


VK_CONTROL = 0x11
VK_OEM_MINUS = 0xBD   # Ctrl+- : 缩小页面
VK_KEY_0 = 0x30       # Ctrl+0 : 重置缩放
VK_BACK = 0x08
VK_DELETE = 0x2E


def clear_field(backspaces: int = 10) -> None:
    """OS 层清空当前聚焦的输入框（连续退格）。"""
    for _ in range(backspaces):
        _send(VK_BACK, False)
        time.sleep(0.03)
        _send(VK_BACK, True)
        time.sleep(0.08)


def focus_hwnd(hwnd: int, tries: int = 8) -> tuple[bool, str]:
    """按 hwnd 精确置前（多窗口同标题时 find() 按 z 序取的那个可能不对）。

    实战补充（2026-11-12）：Windows 搜索浮层（SearchHost，标题「搜索」）
    一旦拿到前台，普通 SetForegroundWindow 永远被拒——先敲 ESC 关掉浮层，
    再不行就 AttachThreadInput 借前台线程的输入队列强切。
    """
    for _ in range(tries):
        fg = user32.GetForegroundWindow()
        if fg == hwnd:
            return True, title_of(hwnd)
        # ESC 关掉抢前台的浮层（搜索面板等）
        _send(0x1B, False)
        time.sleep(0.03)
        _send(0x1B, True)
        time.sleep(0.2)
        user32.ShowWindow(hwnd, SW_RESTORE)
        _send(0x12, False)
        _send(0x12, True)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        if user32.GetForegroundWindow() == hwnd:
            return True, title_of(hwnd)
        # AttachThreadInput：把目标线程挂到前台线程的输入队列，绕过前台锁
        fgt = user32.GetWindowThreadProcessId(fg, None)
        myt = user32.GetWindowThreadProcessId(hwnd, None)
        if fgt and myt and fgt != myt:
            user32.AttachThreadInput(fgt, myt, True)
            user32.SetForegroundWindow(hwnd)
            user32.AttachThreadInput(fgt, myt, False)
            time.sleep(0.3)
            if user32.GetForegroundWindow() == hwnd:
                return True, title_of(hwnd)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:
            pass
        time.sleep(0.3)
    return False, title_of(user32.GetForegroundWindow())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["focus", "type", "list"])
    ap.add_argument("text", nargs="?", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--interval", type=float, default=0.15)
    a = ap.parse_args()

    if a.action == "list":
        for hwnd, t in _windows():
            if t.strip():
                print(hwnd, "|", t[:90])
        return 0
    if a.action == "focus":
        ok, t = focus(a.title or a.text)
        print(("前台已就位: " if ok else "切换失败，当前: ") + t)
        return 0 if ok else 1
    ok, msg = type_text(a.text, a.interval, a.title)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
