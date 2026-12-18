"""Windows on-screen indicator: a small pill that says what Speakeasy is doing.

It shows "Recording 0:07", "Transcribing..." or "Cancelled" and is hidden the
rest of the time, like the notification bubble on GNOME. The window never
takes focus and clicks go through it, so it can't disturb the app you're
dictating into or the focused-window check. winlisten.py owns it and calls
show() and hide() from its UI thread; the window is painted from its own
WM_PAINT, so that thread must be pumping messages.
"""
from __future__ import annotations

import base64
import ctypes
import traceback
import zlib
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_PAINT, WM_ERASEBKGND = 0x000F, 0x0014
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT = 0x8, 0x80, 0x20
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
SW_HIDE = 0
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x10, 0x40
LWA_ALPHA = 0x2
MONITOR_DEFAULTTONEAREST = 2
SRCCOPY = 0x00CC0020
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX = 0x1, 0x4, 0x20, 0x800
TRANSPARENT_BK = 1
PER_MONITOR_AWARE_V2 = -4

BASE_H, MARGIN = 48, 24  # at 96 dpi
# Pill layout at 96 dpi: left pad, badge, gap before the text, right pad.
PAD, BADGE, GAP, TAIL = 6, 36, 12, 20

BACKGROUND = (30, 30, 34)

# A 128x128 alpha mask of a pen on paper (scripts/make_scroll_icon.py draws it).
SCROLL_ICON = (
    "eNrtW11sVEUUPjP3tlgrtN0alaovhJJAAB9MFYMJtlgIGiUmhvBm+kBMNCQ1MTEGYmv0CaMlxgfhofENMULwBWilRbAaIDEm"
    "+AM1EiNERKTbio2we++d48z92Z3t3rs7d2Zbfdjz1Gx67zdzvplzvjlzLkDd6la3utXt/2ZEw2oGTm1L5zHLpjWZugC3Wlvb"
    "Ullra5N41nwEHP2B/kM/ZFPb5ZHBNf7jhvAdwzdR09zRdUCJGfzmq4iO67HU5rkOf7LfaAAW7ODvYKjtAIb7iWUA34uuhwbG"
    "8jgItu6+I/ddY0bwfAAOe1J3EVrwETpoaB5ONunFIgIdsyziPv36K6wBfEbPATb0F6avwYJbWINH9PAtOBS9hKGXnU4TfKaz"
    "/yCLhn6lCYhOymmaDOft4edr2jOp4m/mwfcip7Hbq4Dq0J/5K5wDu7Vcw38XCqPX2gEE2qYCfIZTSyhNmX1tMhqy5+ETmvjZ"
    "CD+bSc0gJScL+N3G+G3p8WG8jl/Hj8Wn9D/FJ0qybN7wKaxcpqAJyvAt27aqGv8fUhmfWM0/Tm+qzsFcfJJi5VTCt2GY/zhY"
    "lYM5+BQe2zXwXHdPdwXr6e7dNfCs7WebJHwb+tDxPDy+tAoHc+IvfKia+Cf8YJ2AT2HtLFelXFhc3VxZGsv40xnYh67DdXgV"
    "4//j4Lk2/uJ4fE7++SAtutU4kPFvNnSpy/AcvgZ2Ar7FyQ81FefgYHsFDmT8v+F1T1mJut4Jjh6Lb8ELkqJ18Kf1YBEl/IEU"
    "+OxUAj4ly9B1URoAPx8lcVDif/qUuhLP494E/1v0rjeLwjSQtZwDUn39tTaewZyrZHnMdpLY+VPxUn6edOTjCU6uj68TlOy/"
    "dmg/qzr/qS6BJOGzQH9RePxOuAOWHhdLT+LgdkdsbJsTf2DxqyNjY+PVbGzsnc6y+LNJ4FNYnT/bCYsABmUOHHwlfgWUxb8U"
    "qUfGZ96s4MPf+XhjG1Bb5sDFTxNeXRb/bYuqWMhmAd/BPjFBEfbF2h+yZQ48dqmNkvnMvw4OB/B9Ys7MxQmJA+a661T2nz6+"
    "h+ebLVII+2I8EgcO9idGwJrgM3d2LVAp7PvTjjjIcfLtedU/gnw7IL+w6wscvIG/tCWnwFrgO/hJAN9XEj4jDp5+pMK2qgF+"
    "nl3KlJAv1QaGGsTIyLzqvzxf3aXkSxx8uYpWLNCa6z8WrO4S8iWV8G3l+rCx/hvBjwP4bTHwzM2tBzqv+u/r31uEDiPLptxy"
    "6SR2vqWsPzX0H4HTvRyBWNaZmOqVW2nn10T/AX1IuMGGoRjvVwj7tdJ/0Tnv+Vjyk8N+rfSfn4Y5+VkvnnwbUuBr6L9A7XPy"
    "XR3yzfVfcNbSJd9c/4ER+eb6z4x8c/1nRr65/ksk/+c2tRshw/wbTz6f/kbFYpgZfiL5ytdBRviJ5I8qlwKN8JPIv3av8pWs"
    "CX4i+b3qlVADfHPyFfVfQe3NbRYwJT+F/iv/ndJ9puSr6D9Z7ZU8SBd9heWSKxX56vpvouxqhljEHsK5BDhpL4IV9F9R7ZXy"
    "wd287UYpBSnJV9d/odqTks/ed4Gf7jonZA7Skq+u/wpqL4Jf7uGxpfx8W8JBWvLV9V+k9qTy8i1R27VlDhyNLgBF/VdUe9Gd"
    "PXOC2m6Rg/TkK+s/Se0FTzVe5MeNoL4ecaBBvrr+K6i9kP4VubDMUuTASU++ov6T1F6RfheL9XWfAxzQaQFR1X+0NPEdiRZ9"
    "gYP9I1r9B2r6r/QMT6D5CrJiyBMcAOg1AOnkXwoPy4HfFa7X7X7RwZdbRnwOXBzPkIWbvwWHS/IO//tUM10wfAItv6EU9D2c"
    "2W1r0q+Db0FPsdbBOBEHVoC2aeDbMCgV1nFyC/+JgGYDmgY+JYU7Bw9zb7WARf3lby0MPoH2oGNGuP7oah+XUliyZ8PC9B9Y"
    "sMFvlxOu3w7iZo/w6LP9AvYsTP+NDXs4/aHraeD6FUf5eLqN+49aVYIIsb4RJW/J9Y27Z8Qvmv1HmZkQn928m+fSyiaC7/2z"
    "XCRKrt/ynZ/+dfuvFl8Og4mLQ40q9G91Mf9+0fUH/AZQvhq7tHYAhePF/ruLYycrVX3GP1sMDfABjj4qu96/42J4fYlWDLTh"
    "bfX+QycDtOnYS3NcHwpUqtUGTWGN4xUzWSVz3D/5Dm3K+A3XkusD8l7U7ICl8EXMMTa2yzWMEEJs2NCwc6Z4xcu8bLtmBhZq"
    "Qq3qLRQq5cdxSvnkN56RD395fFm7CdziciLHlPCnog3SMYzywUtc8Zk0QO9XbIB2Todb4TpKLcssX3Y8TRcDKAzw6bheihZw"
    "6Z6Rs3AwAybfAPABbP4+SKhVLl7yoTnRL2LIf+wEMPwEwYbGrYd/dTG9XT+x4x7D9v9gDQA0rexObV0tYP75Q1jL1HuQ2rX6"
    "BoZQK73V7gOcutWtbnWrW93mz/4FRMiDSw=="
)
ICON_SIZE = 128
STATES = {
    # state: (badge colour, Segoe MDL2 Assets glyph; None draws the pen-on-paper icon)
    "recording": ((226, 59, 59), "\uE720"),
    "transcribing": ((240, 165, 30), None),
    "cancelled": ((140, 140, 150), "\uE711"),
}
POSITIONS = ("top-center", "top-left", "top-right", "bottom-center", "bottom-left", "bottom-right")


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT),
                ("fRestore", wintypes.BOOL), ("fIncUpdate", wintypes.BOOL), ("rgbReserved", ctypes.c_byte * 32)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


def _sig(func, restype, *argtypes) -> None:
    func.restype = restype
    func.argtypes = list(argtypes)


_sig(user32.DefWindowProcW, LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_sig(user32.RegisterClassW, wintypes.ATOM, ctypes.POINTER(WNDCLASSW))
_sig(user32.CreateWindowExW, wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE,
     wintypes.LPVOID)
_sig(user32.DestroyWindow, wintypes.BOOL, wintypes.HWND)
_sig(user32.ShowWindow, wintypes.BOOL, wintypes.HWND, ctypes.c_int)
_sig(user32.SetWindowPos, wintypes.BOOL, wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     ctypes.c_int, wintypes.UINT)
_sig(user32.SetWindowRgn, ctypes.c_int, wintypes.HWND, wintypes.HRGN, wintypes.BOOL)
_sig(user32.SetLayeredWindowAttributes, wintypes.BOOL, wintypes.HWND, wintypes.COLORREF, wintypes.BYTE,
     wintypes.DWORD)
_sig(user32.InvalidateRect, wintypes.BOOL, wintypes.HWND, ctypes.c_void_p, wintypes.BOOL)
_sig(user32.BeginPaint, wintypes.HDC, wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
_sig(user32.EndPaint, wintypes.BOOL, wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
_sig(user32.GetClientRect, wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_sig(user32.FillRect, ctypes.c_int, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH)
_sig(user32.DrawTextW, ctypes.c_int, wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT),
     wintypes.UINT)
_sig(user32.GetForegroundWindow, wintypes.HWND)
_sig(user32.MonitorFromWindow, wintypes.HANDLE, wintypes.HWND, wintypes.DWORD)
_sig(user32.GetMonitorInfoW, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(MONITORINFO))
_sig(user32.SetThreadDpiAwarenessContext, ctypes.c_void_p, ctypes.c_void_p)
_sig(user32.GetDpiForSystem, wintypes.UINT)
msimg32 = ctypes.WinDLL("msimg32", use_last_error=True)
_sig(msimg32.AlphaBlend, wintypes.BOOL, wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.DWORD)
_sig(gdi32.CreateDIBSection, wintypes.HBITMAP, wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
     ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD)
_sig(gdi32.GetTextExtentPoint32W, wintypes.BOOL, wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
     ctypes.POINTER(wintypes.SIZE))
_sig(user32.GetDC, wintypes.HDC, wintypes.HWND)
_sig(user32.ReleaseDC, ctypes.c_int, wintypes.HWND, wintypes.HDC)
_sig(gdi32.CreateSolidBrush, wintypes.HBRUSH, wintypes.COLORREF)
_sig(gdi32.CreateRoundRectRgn, wintypes.HRGN, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     ctypes.c_int)
_sig(gdi32.CreateFontW, wintypes.HFONT, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
     wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR)
_sig(gdi32.CreateCompatibleDC, wintypes.HDC, wintypes.HDC)
_sig(gdi32.CreateCompatibleBitmap, wintypes.HBITMAP, wintypes.HDC, ctypes.c_int, ctypes.c_int)
_sig(gdi32.SelectObject, wintypes.HGDIOBJ, wintypes.HDC, wintypes.HGDIOBJ)
_sig(gdi32.DeleteObject, wintypes.BOOL, wintypes.HGDIOBJ)
_sig(gdi32.DeleteDC, wintypes.BOOL, wintypes.HDC)
_sig(gdi32.Ellipse, wintypes.BOOL, wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
_sig(gdi32.GetStockObject, wintypes.HGDIOBJ, ctypes.c_int)
_sig(gdi32.SetBkMode, ctypes.c_int, wintypes.HDC, ctypes.c_int)
_sig(gdi32.SetTextColor, wintypes.COLORREF, wintypes.HDC, wintypes.COLORREF)
_sig(gdi32.BitBlt, wintypes.BOOL, wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
     wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD)
_sig(kernel32.GetModuleHandleW, wintypes.HMODULE, wintypes.LPCWSTR)


def _colorref(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    return r | (g << 8) | (b << 16)


def _scale_for(monitor) -> float:
    try:
        shcore = ctypes.WinDLL("shcore")
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        # 0 = MDT_EFFECTIVE_DPI
        if shcore.GetDpiForMonitor(monitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0 and dpi_x.value:
            return dpi_x.value / 96
    except (OSError, AttributeError):
        pass
    return (user32.GetDpiForSystem() or 96) / 96


class _RealPixels:
    """Use real screen pixels in this block, whatever window's message is being handled.

    The listener process isn't DPI aware, and while one of its other windows
    handles a message (the timer that drives show()) the thread is switched to
    that window's context. Sizes and positions given then are scaled, so the
    pill ended up the wrong size and its corners and text were cut off.
    """

    def __enter__(self):
        try:
            self.previous = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(PER_MONITOR_AWARE_V2))
        except (OSError, AttributeError):
            self.previous = None

    def __exit__(self, *exc):
        if self.previous:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(self.previous))


class Overlay:
    CLASS = "SpeakeasyOverlay"

    def __init__(self, position: str = "top-center", opacity: float = 0.92) -> None:
        self.position = position if position in POSITIONS else "top-center"
        self.alpha = max(40, min(255, int(255 * float(opacity))))
        self.hwnd = None
        self.visible = False
        self.state = ""
        self.text = ""
        self._geometry: tuple[int, int, int, int] | None = None
        self._icon: tuple[int, int] | None = None  # (size in px, HBITMAP)
        self._wndproc = WNDPROC(self._on_message)  # must outlive the window

    def create(self) -> None:
        try:
            # Windows created after this are sharp on high-DPI screens, and
            # positions are real pixels.
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(PER_MONITOR_AWARE_V2))
        except (OSError, AttributeError):
            pass
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=hinst, lpszClassName=self.CLASS)
        user32.RegisterClassW(ctypes.byref(wc))
        style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE
        self.hwnd = user32.CreateWindowExW(style, self.CLASS, "Speakeasy status", WS_POPUP, 0, 0, BASE_H, BASE_H,
                                           None, None, hinst, None)
        if not self.hwnd:
            raise OSError(f"overlay CreateWindowExW failed ({ctypes.get_last_error()})")
        user32.SetLayeredWindowAttributes(self.hwnd, 0, self.alpha, LWA_ALPHA)

    def destroy(self) -> None:
        if self._icon:
            gdi32.DeleteObject(self._icon[1])
            self._icon = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None
            self.visible = False

    def show(self, state: str, text: str) -> None:
        if not self.hwnd or state not in STATES:
            return
        if self.visible and (state, text) == (self.state, self.text):
            return
        self.state, self.text = state, text
        with _RealPixels():
            self._place()
            self.visible = True
            user32.InvalidateRect(self.hwnd, None, False)

    def hide(self) -> None:
        if self.hwnd and self.visible:
            user32.ShowWindow(self.hwnd, SW_HIDE)
            self.visible = False
            self.state = self.text = ""

    def _place(self) -> None:
        """Size and position it on the screen of the window you're working in."""
        monitor = user32.MonitorFromWindow(user32.GetForegroundWindow(), MONITOR_DEFAULTTONEAREST)
        info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        user32.GetMonitorInfoW(monitor, ctypes.byref(info))
        work = info.rcWork
        scale = _scale_for(monitor)
        h, margin = round(BASE_H * scale), round(MARGIN * scale)
        # As wide as its text needs, so the pill hugs it.
        w = round((PAD + BADGE + GAP + TAIL) * h / BASE_H) + self._text_width(h) + 2
        vertical, horizontal = self.position.split("-")
        x = {"left": work.left + margin, "right": work.right - w - margin,
             "center": work.left + (work.right - work.left - w) // 2}[horizontal]
        y = work.top + margin if vertical == "top" else work.bottom - h - margin
        geometry = (x, y, w, h)
        flags = SWP_NOACTIVATE | SWP_SHOWWINDOW
        user32.SetWindowPos(self.hwnd, wintypes.HWND(-1), x, y, w, h, flags)  # -1 = HWND_TOPMOST
        if geometry != self._geometry:
            self._geometry = geometry
            # The system owns the region once it's set.
            user32.SetWindowRgn(self.hwnd, gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, h, h), True)

    def _text_width(self, h: int) -> int:
        screen = user32.GetDC(None)
        font = self._font(round(17 * h / BASE_H), 600, "Segoe UI")
        previous = gdi32.SelectObject(screen, font)
        size = wintypes.SIZE()
        gdi32.GetTextExtentPoint32W(screen, self.text, len(self.text), ctypes.byref(size))
        gdi32.SelectObject(screen, previous)
        gdi32.DeleteObject(font)
        user32.ReleaseDC(None, screen)
        return size.cx

    def _icon_bitmap(self, n: int):
        """The pen-on-paper mask scaled to n x n, white, with per-pixel alpha."""
        if self._icon and self._icon[0] == n:
            return self._icon[1]
        if self._icon:
            gdi32.DeleteObject(self._icon[1])
        mask = zlib.decompress(base64.b64decode(SCROLL_ICON))
        header = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=n, biHeight=-n,
                                  biPlanes=1, biBitCount=32)
        bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(None, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        pixels = (ctypes.c_uint32 * (n * n)).from_address(bits.value)
        for y in range(n):
            y0, y1 = y * ICON_SIZE // n, max(y * ICON_SIZE // n + 1, (y + 1) * ICON_SIZE // n)
            for x in range(n):
                x0, x1 = x * ICON_SIZE // n, max(x * ICON_SIZE // n + 1, (x + 1) * ICON_SIZE // n)
                total = sum(sum(mask[r * ICON_SIZE + x0:r * ICON_SIZE + x1]) for r in range(y0, y1))
                a = min(255, total // ((y1 - y0) * (x1 - x0)))
                pixels[y * n + x] = (a << 24) | (a << 16) | (a << 8) | a  # premultiplied white
        self._icon = (n, bitmap)
        return bitmap

    def _draw_icon(self, mem, circle) -> None:
        size = round((circle.right - circle.left) * 0.74)
        bitmap = self._icon_bitmap(size)
        source = gdi32.CreateCompatibleDC(mem)
        previous = gdi32.SelectObject(source, bitmap)
        x = (circle.left + circle.right - size) // 2
        y = (circle.top + circle.bottom - size) // 2
        msimg32.AlphaBlend(mem, x, y, size, size, source, 0, 0, size, size, 0x01FF0000)  # 255, AC_SRC_ALPHA
        gdi32.SelectObject(source, previous)
        gdi32.DeleteDC(source)

    def _font(self, height: int, weight: int, face: str):
        return gdi32.CreateFontW(-height, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0, face)

    def _paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            rect = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rect))
            w, h = rect.right, rect.bottom
            scale = h / BASE_H
            pad = round(PAD * scale)
            accent, glyph = STATES.get(self.state, STATES["cancelled"])

            # Draw off-screen and copy once, so the text doesn't flicker.
            mem = gdi32.CreateCompatibleDC(hdc)
            bitmap = gdi32.CreateCompatibleBitmap(hdc, w, h)
            old_bitmap = gdi32.SelectObject(mem, bitmap)
            background = gdi32.CreateSolidBrush(_colorref(BACKGROUND))
            badge = gdi32.CreateSolidBrush(_colorref(accent))
            text_font = self._font(round(17 * scale), 600, "Segoe UI")
            glyph_font = self._font(round(18 * scale), 400, "Segoe MDL2 Assets")
            try:
                user32.FillRect(mem, ctypes.byref(rect), background)
                diameter = h - 2 * pad
                circle = wintypes.RECT(pad, pad, pad + diameter, pad + diameter)
                old_pen = gdi32.SelectObject(mem, gdi32.GetStockObject(8))  # NULL_PEN
                old_brush = gdi32.SelectObject(mem, badge)
                gdi32.Ellipse(mem, circle.left, circle.top, circle.right + 1, circle.bottom + 1)
                gdi32.SelectObject(mem, old_brush)
                gdi32.SelectObject(mem, old_pen)

                gdi32.SetBkMode(mem, TRANSPARENT_BK)
                gdi32.SetTextColor(mem, _colorref((255, 255, 255)))
                old_font = gdi32.SelectObject(mem, glyph_font)
                if glyph is None:
                    self._draw_icon(mem, circle)
                else:
                    user32.DrawTextW(mem, glyph, -1, ctypes.byref(circle),
                                     DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                gdi32.SelectObject(mem, text_font)
                label = wintypes.RECT(circle.right + round(GAP * scale), 0, w - round(TAIL * scale), h)
                user32.DrawTextW(mem, self.text, -1, ctypes.byref(label),
                                 DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                gdi32.SelectObject(mem, old_font)
                gdi32.BitBlt(hdc, 0, 0, w, h, mem, 0, 0, SRCCOPY)
            finally:
                gdi32.SelectObject(mem, old_bitmap)
                for obj in (bitmap, background, badge, text_font, glyph_font):
                    gdi32.DeleteObject(obj)
                gdi32.DeleteDC(mem)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def _on_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_PAINT:
                self._paint(hwnd)
                return 0
            if msg == WM_ERASEBKGND:
                return 1
        except Exception:
            traceback.print_exc()
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
