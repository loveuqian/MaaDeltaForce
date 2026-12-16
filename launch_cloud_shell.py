from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import winreg
except ImportError:
    winreg = None  # type: ignore[assignment]


BASE_DIR = Path(__file__).resolve().parent
SHELL_DIR = BASE_DIR / "cloud-shell"
SHELL_EXE = SHELL_DIR / "maaend-cloud.exe"
DEFAULT_INJECT = SHELL_DIR / "start_inject.js"

ENV_PROFILES = {
    "prod": {
        "title": "DeltaForce CloudShell",
        "user_data_dir": SHELL_DIR / "cache" / "start-qq" / "WebView2",
        "debug_port": 0,
        "url": "https://start.qq.com/game/special-all/?ADTAG=10000000#/game/600185?pass=1",
    },
    "dev": {
        "title": "DeltaForce CloudShell [DEV]",
        "user_data_dir": SHELL_DIR / "cache" / "dev" / "WebView2",
        "debug_port": 9229,
        "url": "https://start.qq.com/game/special-all/?ADTAG=10000000#/game/600185?pass=1",
    },
}


def instance_name() -> str:
    """多开实例标识：默认取项目目录名（复制多份文件夹即多账号），MAADF_INSTANCE 可覆盖。"""
    return os.environ.get("MAADF_INSTANCE", "").strip() or BASE_DIR.name


def cloud_shell_title(env_name: str) -> str:
    base = ENV_PROFILES.get(env_name, ENV_PROFILES["prod"])["title"]
    return f"{base} [{instance_name()}]"


def cloud_shell_window_regex(env_name: str) -> str:
    return "^" + re.escape(cloud_shell_title(env_name)) + "$"


def build_webhook_payload(title: str, msg: str) -> dict[str, Any]:
    """统一通知 payload：标题与正文都带实例目录名，多开时能分辨是哪个账号。"""
    inst = instance_name()
    tagged_msg = f"[{inst}] {msg}"
    return {
        "msg_type": "text",
        "msgtype": "text",
        "title": f"{title} · {inst}",
        "body": tagged_msg,
        "content": {"text": tagged_msg},
        "text": {"content": tagged_msg},
    }


def close_instance_cloud_shell(env_name: str, timeout_sec: float = 3.0) -> int:
    """仅关闭当前实例标题对应的外壳窗口，按实例名隔离，绝不误杀其他多开账号。"""
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    title_pat = re.compile(cloud_shell_window_regex(env_name))
    hwnds: list[int] = []
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        if cls_buf.value == "MaaEnd.CloudShell" and title_pat.search(title_buf.value):
            hwnds.append(int(hwnd))
        return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    if not hwnds:
        return 0
    for hwnd in hwnds:
        user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
    deadline = time.time() + max(0.5, timeout_sec)
    while time.time() < deadline and any(user32.IsWindow(wintypes.HWND(h)) for h in hwnds):
        time.sleep(0.1)
    remaining = [h for h in hwnds if user32.IsWindow(wintypes.HWND(h))]
    if remaining:
        kernel32 = ctypes.windll.kernel32
        pids: set[int] = set()
        for hwnd in remaining:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            if pid.value:
                pids.add(int(pid.value))
        for pid in pids:
            handle = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 0)
                finally:
                    kernel32.CloseHandle(handle)
    return len(hwnds)


WEBVIEW2_CLIENT_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_DOWNLOAD_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"


def is_webview2_installed() -> bool:
    """检测系统是否已安装 Microsoft Edge WebView2 Runtime（便携版启动前兜底校验）。"""
    if winreg is None:
        return True
    checks = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
    )
    for root, subkey in checks:
        try:
            with winreg.OpenKey(root, subkey) as key:
                pv, _ = winreg.QueryValueEx(key, "pv")
                if str(pv or "").strip():
                    return True
        except OSError:
            continue
    return False


def detect_dead_local_system_proxy(timeout: float = 0.25) -> str:
    """检测 Windows 系统代理是否指向已停止监听的本机代理端口（如残留的 127.0.0.1:7890），命中时返回代理地址。"""
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not int(enabled):
                return ""
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return ""

    raw = str(server or "").strip()
    if not raw:
        return ""
    # 兼容 "127.0.0.1:7890" 与 "http=127.0.0.1:7890;https=127.0.0.1:7890"
    m = re.search(r"(?:https?=)?((?:127\.0\.0\.1|localhost)):(\d{2,5})", raw, re.IGNORECASE)
    if not m:
        return ""
    host, port = m.group(1), int(m.group(2))
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return ""  # 代理端口存活，正常工作
    except ConnectionRefusedError:
        return f"{host}:{port}"
    except OSError:
        return ""


def seed_dev_profile_if_needed(dev_dir: Path, prod_dir: Path, fresh: bool = False) -> None:
    """首次启动 dev 环境时，从 prod 克隆一份独立登录缓存，既免重登又完全隔离后续读写。"""
    if fresh or dev_dir.exists() or not prod_dir.exists():
        return
    print(f"[DEV] 首次初始化隔离缓存，正在从 prod 复制登录态: {prod_dir} -> {dev_dir}")
    dev_dir.parent.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns("LOCK", "Singleton*", "*.tmp", "Crashpad*")
    try:
        shutil.copytree(prod_dir, dev_dir, ignore=ignore, dirs_exist_ok=True)
        print("[DEV] 隔离缓存复制完成（后续读写与 prod 完全独立）")
    except Exception as exc:
        print(f"[DEV] 复制 prod 缓存时部分文件被跳过（不影响启动）: {exc}")


def build_command(args: argparse.Namespace) -> list[str]:
    if not SHELL_EXE.is_file():
        raise FileNotFoundError(f"未找到外壳程序: {SHELL_EXE}")

    profile = ENV_PROFILES[args.env]
    url = args.url or profile["url"]
    title = args.title or cloud_shell_title(args.env)
    debug_port = args.debug_port if args.debug_port is not None else profile["debug_port"]
    user_data_dir = Path(args.user_data_dir).resolve() if args.user_data_dir else profile["user_data_dir"].resolve()

    if args.env == "dev" and not args.user_data_dir:
        seed_dev_profile_if_needed(
            user_data_dir,
            ENV_PROFILES["prod"]["user_data_dir"].resolve(),
            fresh=args.fresh_profile,
        )

    user_data_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(SHELL_EXE),
        "--url",
        url,
        "--title",
        title,
        "--width",
        str(args.width),
        "--height",
        str(args.height),
        "--user-data-dir",
        str(user_data_dir),
    ]

    if args.inject and not args.no_inject:
        inject_path = Path(args.inject).resolve()
        if not inject_path.is_file():
            raise FileNotFoundError(f"未找到注入脚本: {inject_path}")
        cmd.extend(["--inject", str(inject_path)])

    if debug_port > 0:
        cmd.extend(["--debug-port", str(debug_port)])

    if args.devtools:
        cmd.append("--devtools")

    return cmd


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 DeltaForceSS 云游戏套壳浏览器（支持 prod / dev 环境隔离）")
    parser.add_argument("--env", choices=["prod", "dev"], default="prod", help="运行环境：prod=生产(无调试端口), dev=开发(开启 CDP 9229 + 独立缓存)")
    parser.add_argument("--url", default="", help="目标网址（留空则使用当前环境默认值）")
    parser.add_argument("--title", default="", help="窗口标题（留空则按环境 + 实例目录名自动区分）")
    parser.add_argument("--width", type=int, default=1280, help="客户区宽度 (默认: 1280)")
    parser.add_argument("--height", type=int, default=720, help="客户区高度 (默认: 720)")
    parser.add_argument("--user-data-dir", default="", help="自定义 WebView2 用户数据目录")
    parser.add_argument("--fresh-profile", action="store_true", help="dev 环境下不从 prod 复制登录态，使用全新空白缓存")
    parser.add_argument(
        "--inject",
        default=str(DEFAULT_INJECT),
        help=f"自定义注入 JS 路径 (默认: {DEFAULT_INJECT})",
    )
    parser.add_argument("--no-inject", action="store_true", help="不传 --inject（使用外壳默认脚本）")
    parser.add_argument("--debug-port", type=int, default=None, help="覆盖远程调试端口（prod 默认 0，dev 默认 9229）")
    parser.add_argument("--devtools", action="store_true", help="启动时打开 DevTools")
    parser.add_argument("--wait", action="store_true", help="阻塞等待外壳窗口关闭后再退出")
    args = parser.parse_args()

    if not is_webview2_installed():
        print(
            f"[{args.env.upper()}] ❌ 未检测到 Microsoft Edge WebView2 Runtime，云游戏外壳无法运行。"
            f"请先安装：{WEBVIEW2_DOWNLOAD_URL}"
        )
        return 2

    cmd = build_command(args)
    print(f"[{args.env.upper()}] 启动命令:", subprocess.list2cmdline(cmd))

    # 强制为 maaend-cloud.exe 启用 HIGHDPIAWARE，避免 Win10/11 150%+ 系统缩放下出现
    # 窗口物理尺寸放大而 WebView2 画布停留在左上角 2/3 的大面积黑边错位（FB-20261207-F8AC12F3）
    shell_env = dict(os.environ)
    existing_compat = shell_env.get("__COMPAT_LAYER", "").strip()
    if "HIGHDPIAWARE" not in existing_compat.upper():
        shell_env["__COMPAT_LAYER"] = f"{existing_compat} HIGHDPIAWARE".strip()

    # 若检测到系统残留死代理（如代理软件退出未关系统代理），自动为 WebView2 传入 --no-proxy-server，
    # 彻底避免云游戏窗口因代理拒绝连接陷入纯白屏（FB-20261208-056AC29E）
    dead_proxy = detect_dead_local_system_proxy()
    if dead_proxy:
        print(
            f"[{args.env.upper()}] ⚠️ 检测到本机系统代理 {dead_proxy} 未在监听，"
            "已自动为云游戏外壳绕过失效代理以防止页面白屏"
        )
        extra_args = shell_env.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").strip()
        if "--no-proxy-server" not in extra_args:
            shell_env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"{extra_args} --no-proxy-server".strip()

    proc = subprocess.Popen(cmd, cwd=str(SHELL_DIR), env=shell_env)
    print(f"[{args.env.upper()}] 已启动套壳浏览器 (PID={proc.pid})")

    if args.wait:
        return proc.wait()
    # 短暂观测 0.5s，若外壳进程立刻异常退出则直接返回非零码并提示，避免上层误判成功
    time.sleep(0.5)
    rc = proc.poll()
    if rc is not None and rc != 0:
        print(f"[{args.env.upper()}] ❌ 云游戏外壳启动后立即异常退出 (exit={rc})，请确认已安装 Microsoft Edge WebView2 Runtime。")
        return int(rc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
