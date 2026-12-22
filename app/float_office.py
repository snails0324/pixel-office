"""啟動三方像素辦公室的浮動（迷你）視窗。

Windows：用 Edge/Chrome 的 app 模式開一個置頂的小視窗。伺服器預設一直執行（關掉視窗也不停），
         設定 auto_shutdown_minutes > 0 才會在沒有任何辦公室頁面這麼久之後自動收掉。
macOS / Linux：用找得到的 Chromium 系瀏覽器開 app 視窗（不支援置頂），找不到就用預設瀏覽器。
"""
import argparse
import ctypes
import http.client
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import webbrowser

HERE = Path(__file__).resolve().parent
TITLE = "迷你辦公室"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
SPI_GETWORKAREA = 0x0030
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
LIFECYCLE_INTERVAL = 5
# A background tab may poll only once per minute, even before the window closes.
INACTIVE_CHECK_LIMIT = 13
FAILED_CHECK_LIMIT = 3
ACTIVITY_KEYS = ("full_active", "chat_running", "local_running")

if os.name == "nt":
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    # GWL_EXSTYLE holds a 32-bit value on both 32-bit and 64-bit Windows.
    signatures = (
        ("SystemParametersInfoW", wintypes.BOOL,
         (wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.RECT), wintypes.UINT)),
        ("EnumWindows", wintypes.BOOL, (WNDENUMPROC, wintypes.LPARAM)),
        ("IsWindowVisible", wintypes.BOOL, (wintypes.HWND,)),
        ("IsWindow", wintypes.BOOL, (wintypes.HWND,)),
        ("GetWindowTextLengthW", ctypes.c_int, (wintypes.HWND,)),
        ("GetWindowTextW", ctypes.c_int, (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)),
        ("SetWindowPos", wintypes.BOOL,
         (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
          ctypes.c_int, wintypes.UINT)),
        ("GetWindowLongW", wintypes.LONG, (wintypes.HWND, ctypes.c_int)),
        ("SetWindowLongW", wintypes.LONG, (wintypes.HWND, ctypes.c_int, wintypes.LONG)),
        ("SetLayeredWindowAttributes", wintypes.BOOL,
         (wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD)),
    )
    for name, restype, argtypes in signatures:
        function = getattr(user32, name)
        function.restype = restype
        function.argtypes = argtypes


def api_status(port, timeout=1.0):
    """Return True for office state, False for a foreign response, or None for no response."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/api/state")
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            data = json.loads(response.read(1024 * 1024))
            return isinstance(data, dict) and isinstance(data.get("agents"), list)
    except (ConnectionRefusedError, ConnectionResetError, TimeoutError):
        return None
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def api_lifecycle(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
    try:
        connection.request("GET", "/api/lifecycle")
        with connection.getresponse() as response:
            if response.status != 200:
                return None
            data = json.loads(response.read(4096))
        if not isinstance(data, dict) or any(type(data.get(key)) is not bool for key in ACTIVITY_KEYS):
            return None
        handoff = data.get("handoff_until")
        if "handoff_until" not in data or (handoff is not None and (
                type(handoff) not in (int, float) or not math.isfinite(handoff))):
            return None
        return data
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return None
    finally:
        connection.close()


def auto_shutdown_minutes():
    """office_config.json 的 auto_shutdown_minutes：0（預設）= 不自動關伺服器。

    以前視窗關掉約 1 分鐘就會收掉伺服器，但 Edge 會讓背景分頁降頻、甚至睡眠，
    完整頁明明還開著也停止輪詢 → 伺服器被誤關、網頁斷線。所以預設不再自動關。
    """
    path = os.environ.get("OFFICE_CONFIG") or Path.home() / ".claude" / "orchestration" / "office_config.json"
    try:
        with open(path, encoding="utf-8-sig") as f:
            value = json.load(f).get("auto_shutdown_minutes", 0)
    except (OSError, ValueError, AttributeError):
        return 0
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0


def keep_serving(child, port):
    """視窗關掉之後：預設讓伺服器繼續跑；有設定 auto_shutdown_minutes 才等它閒置後關掉。"""
    minutes = auto_shutdown_minutes()
    if not minutes:
        print(f"伺服器會持續執行：完整頁 http://127.0.0.1:{port}/ 隨時可開。"
              "要關掉就結束這個 python 程式（或重開機）。", flush=True)
        child.wait()
        return
    wait_for_inactivity(child, port, max(INACTIVE_CHECK_LIMIT, round(minutes * 60 / LIFECYCLE_INTERVAL)))


def shutdown_check(lifecycle, now, inactive_checks, failed_checks, limit=INACTIVE_CHECK_LIMIT):
    """Return the updated inactive and failure counts and the shutdown decision."""
    if lifecycle is None:
        failed_checks += 1
        return 0, failed_checks, failed_checks >= FAILED_CHECK_LIMIT
    handoff = lifecycle["handoff_until"]
    if any(lifecycle[key] for key in ACTIVITY_KEYS) or (handoff is not None and now < handoff):
        return 0, 0, False
    inactive_checks += 1
    return inactive_checks, 0, inactive_checks >= limit


def wait_for_inactivity(child, port, limit=INACTIVE_CHECK_LIMIT):
    inactive_checks = failed_checks = 0
    announced = False
    while child.poll() is None:
        time.sleep(LIFECYCLE_INTERVAL)
        if child.poll() is not None:
            return
        lifecycle = api_lifecycle(port)
        inactive_checks, failed_checks, should_stop = shutdown_check(
            lifecycle, time.time(), inactive_checks, failed_checks, limit)
        if should_stop:
            return
        if inactive_checks == failed_checks == 0 and not announced:
            print("迷你視窗已關閉，完整頁仍在使用，伺服器繼續執行", flush=True)
            announced = True


def spawn_server(port):
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    try:
        return subprocess.Popen(
            [str(executable), str(HERE / "office_server.py"), "--port", str(port)],
            cwd=HERE, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise RuntimeError(f"無法啟動 office_server.py：{exc}") from exc


def invalid_api(port):
    return RuntimeError(f"連接埠 {port} 已有服務，但 /api/state 未回傳有效的辦公室狀態。")


def wait_for_server(child, port):
    deadline = time.monotonic() + 10
    while (remaining := deadline - time.monotonic()) > 0:
        status = api_status(port, min(1.0, remaining))
        if status is True:
            print(f"本機伺服器已就緒（連接埠 {port}）。")
            return
        if status is False:
            raise invalid_api(port)
        if child.poll() is not None:
            raise RuntimeError(f"無法啟動本機伺服器（連接埠 {port} 可能已被其他程式占用）。")
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"本機伺服器在 10 秒內未就緒（連接埠 {port}）。")


def stop_server(child):
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def dpi_awareness():
    try:
        set_awareness = ctypes.WinDLL("shcore").SetProcessDpiAwareness
        set_awareness.argtypes = (ctypes.c_int,)
        set_awareness.restype = ctypes.c_long
        if set_awareness(2) == 0:
            return
    except (AttributeError, OSError):
        pass
    user32.SetProcessDPIAware()


def find_browser():
    roots = [os.environ.get(name) for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for relative in (Path("Microsoft/Edge/Application/msedge.exe"),
                     Path("Google/Chrome/Application/chrome.exe")):
        for root in roots:
            if root and (candidate := Path(root) / relative).is_file():
                return candidate
    return None


def find_browser_posix():
    """macOS / Linux 上找 Chromium 系瀏覽器（支援 --app 視窗）。"""
    if sys.platform == "darwin":
        for app in ("Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser"):
            candidate = Path("/Applications") / f"{app}.app" / "Contents" / "MacOS" / app
            if candidate.is_file():
                return candidate
        return None
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "microsoft-edge", "brave-browser"):
        if found := shutil.which(name):
            return Path(found)
    return None


def run_posix(url, args, child):
    browser = find_browser_posix()
    if browser:
        if sys.platform == "darwin":
            profile = Path.home() / "Library" / "Application Support" / "PixelOffice" / "browser-profile"
        else:
            profile = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pixel-office" / "browser-profile"
        subprocess.Popen([str(browser), f"--app={url}", f"--user-data-dir={profile}",
                          f"--window-size={args.width},{args.height}", "--no-first-run",
                          "--no-default-browser-check"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("迷你辦公室已開啟（這個系統不支援視窗置頂）。")
    else:
        print("找不到 Chrome / Edge / Chromium，改用預設瀏覽器。")
        if not webbrowser.open(url):
            raise RuntimeError(f"無法開啟瀏覽器，請自己打開 {url}")
    if child is not None and child.poll() is None:
        print("伺服器執行中，按 Ctrl+C 結束。")
        child.wait()


def position(width, height, corner):
    rect = wintypes.RECT()
    if not user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        raise RuntimeError("無法取得 Windows 工作區。")
    margin = 16
    x = rect.right - width - margin if corner.endswith("r") else rect.left + margin
    y = rect.bottom - height - margin if corner.startswith("b") else rect.top + margin
    return x, y


def titled_windows():
    matches = []

    @WNDENUMPROC
    def collect(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title, len(title))
                if TITLE in title.value:
                    matches.append(hwnd)
        return True

    ctypes.set_last_error(0)
    if not user32.EnumWindows(collect, 0) and (error := ctypes.get_last_error()):
        raise ctypes.WinError(error)
    return matches


def set_opacity(hwnd, opacity):
    ctypes.set_last_error(0)
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if not style and (error := ctypes.get_last_error()):
        raise ctypes.WinError(error)
    ctypes.set_last_error(0)
    previous_style = user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
    if not previous_style and (error := ctypes.get_last_error()):
        raise ctypes.WinError(error)
    if not user32.SetLayeredWindowAttributes(hwnd, 0, round(opacity * 255), LWA_ALPHA):
        raise ctypes.WinError(ctypes.get_last_error())


def watch_window(hwnd, opacity, topmost):
    missing_since = None
    next_topmost = 0
    apply_opacity = opacity < 1.0
    while True:
        now = time.monotonic()
        if user32.IsWindow(hwnd):
            missing_since = None
            if topmost and now >= next_topmost:
                flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                if not user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags):
                    if user32.IsWindow(hwnd):
                        print("警告：無法設定視窗置頂，稍後會重試。", file=sys.stderr)
                next_topmost = now + 2
            if apply_opacity:
                try:
                    set_opacity(hwnd, opacity)
                except OSError as exc:
                    if user32.IsWindow(hwnd):
                        print(f"警告：無法設定視窗透明度：{exc}", file=sys.stderr)
                apply_opacity = False
        else:
            if missing_since is None:
                missing_since = now
            if now - missing_since >= 3:
                return
        time.sleep(0.25)


def launch_app(browser, url, args):
    x, y = position(args.width, args.height, args.corner)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("找不到 LOCALAPPDATA，無法建立獨立瀏覽器設定檔。")
    profile = Path(local_app_data) / "PixelOffice" / "edge-profile"
    existing = set(titled_windows())
    command = [
        str(browser), f"--app={url}", f"--user-data-dir={profile}",
        f"--window-size={args.width},{args.height}", f"--window-position={x},{y}",
        "--no-first-run", "--no-default-browser-check",
    ]
    subprocess.Popen(command, cwd=HERE, creationflags=CREATE_NO_WINDOW)
    print("正在等待迷你辦公室視窗…")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for hwnd in titled_windows():
            if hwnd not in existing:
                print("浮動辦公室已啟動。")
                watch_window(hwnd, args.opacity, not args.no_top)
                print("迷你辦公室視窗已關閉。")
                return
        time.sleep(0.25)
    raise RuntimeError("15 秒內找不到迷你辦公室視窗。")


def show_error(text):
    """用 pythonw / pyw 啟動時沒有主控台，錯誤訊息會直接消失 → 改跳出視窗。"""
    if os.name == "nt" and sys.stderr is None:
        try:
            ctypes.windll.user32.MessageBoxW(None, text, "像素辦公室", 0x10)
        except (AttributeError, OSError):
            pass


def main():
    parser = argparse.ArgumentParser(
        description="啟動三方像素辦公室的浮動視窗",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--port", type=int, default=8765, help="本機伺服器連接埠")
    parser.add_argument("--width", type=int, default=420, help="視窗寬度")
    parser.add_argument("--height", type=int, default=360, help="視窗高度")
    parser.add_argument("--corner", choices=("br", "bl", "tr", "tl"), default="br", help="工作區角落")
    parser.add_argument("--opacity", type=float, default=1.0, help="視窗不透明度（0.3–1.0）")
    parser.add_argument("--no-top", action="store_true", help="停用置頂")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port 必須介於 1 和 65535 之間")
    if min(args.width, args.height) < 1:
        parser.error("--width 和 --height 必須大於 0")
    if not 0.3 <= args.opacity <= 1.0:
        parser.error("--opacity 必須介於 0.3 和 1.0 之間")
    child = None
    try:
        if os.name == "nt":
            dpi_awareness()
        status = api_status(args.port)
        if status is True:
            print("沿用現有辦公室伺服器。")
        elif status is False:
            raise invalid_api(args.port)
        else:
            child = spawn_server(args.port)
            wait_for_server(child, args.port)

        url = f"http://127.0.0.1:{args.port}/?mini=1"
        if os.name != "nt":
            run_posix(url, args, child)
            return 0
        browser = find_browser()
        if browser:
            launch_app(browser, url, args)
            if child is not None:
                keep_serving(child, args.port)
        else:
            print("找不到 Edge 或 Chrome，改用預設瀏覽器。此模式無法置頂。")
            if not webbrowser.open(url):
                raise RuntimeError("無法開啟預設瀏覽器。")
            if child is not None and child.poll() is None:
                print("伺服器將保持執行。按 Ctrl+C 可結束。")
                child.wait()
        return 0
    except (RuntimeError, OSError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        show_error(f"像素辦公室無法啟動：\n{exc}")
        return 1
    except KeyboardInterrupt:
        print("收到中止指令。")
        return 130
    finally:
        stop_server(child)


if __name__ == "__main__":
    raise SystemExit(main())
