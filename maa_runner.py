from __future__ import annotations

import argparse
import ctypes
import os
from ctypes import wintypes
import json
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from maa.controller import (
    CustomController,
    MaaWin32InputMethodEnum,
    MaaWin32ScreencapMethodEnum,
    Win32Controller,
)
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.actions import BlackSiteCraftOrchestrator, BlackSiteFetchProfitsAction
from cdp_controller import CdpCloudController
from launch_cloud_shell import cloud_shell_window_regex


PROJECT_ROOT = Path(__file__).resolve().parent
RESOURCE_DIR = PROJECT_ROOT / "resource"

AUTO_LAUNCH_TASKS = {
    "CloudStartEntry",
    "EnterBlackSiteEntry",
    "BlackSiteAutoCraftEntry",
    "BlackSiteCraftLoopEntry",
    "BlackSiteProfitCraftEntry",
    "BlackSiteProfitLoopEntry",
}


class StaticImageController(CustomController):
    """离线测试用控制器：用本地静态截图验证 MaaFramework Pipeline 与 PP-OCRv6。"""

    def __init__(self, image_path: Path) -> None:
        super().__init__()
        if not image_path.is_file():
            raise FileNotFoundError(f"无法读取测试图片: {image_path}")
        with Image.open(image_path) as pil_img:
            rgb = np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
        self._img = np.ascontiguousarray(rgb[:, :, ::-1])

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return "static-image-test"

    def screencap(self) -> np.ndarray:
        return self._img.copy()

    def click(self, x: int, y: int) -> bool:
        print(f"[StaticImageController] click({x}, {y})")
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        print(f"[StaticImageController] touch_down({contact}, {x}, {y})")
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_up(self, contact: int) -> bool:
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        print(f"[StaticImageController] swipe({x1},{y1} -> {x2},{y2}, {duration}ms)")
        return True

    def key_down(self, keycode: int) -> bool:
        print(f"[StaticImageController] key_down({keycode})")
        return True

    def key_up(self, keycode: int) -> bool:
        return True

    def click_key(self, keycode: int) -> bool:
        print(f"[StaticImageController] click_key({keycode})")
        return True

    def input_text(self, text: str) -> bool:
        print(f"[StaticImageController] input_text({text!r})")
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        print(f"[StaticImageController] scroll({dx}, {dy})")
        return True

    def start_app(self, intent: str) -> bool:
        return True

    def stop_app(self, intent: str) -> bool:
        return True


def find_target_hwnd(class_regex: str, window_regex: str) -> tuple[int, str, str]:
    cls_pat = re.compile(class_regex)
    win_pat = re.compile(window_regex)
    windows = Toolkit.find_desktop_windows()
    for w in windows:
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            return w.hwnd, w.class_name, w.window_name
    if "UnrealWindow" in class_regex:
        hint = "请先启动《三角洲行动》本地客户端后再重试。"
    else:
        hint = "请先在 GUI 中点击「启动云游戏外壳」，或运行 scripts/launch_start_cloud.bat。"
    raise RuntimeError(
        f"未找到目标窗口 (class_regex={class_regex!r}, window_regex={window_regex!r})。\n{hint}"
    )


def _cloud_shell_window_regex(env_name: str) -> str:
    return cloud_shell_window_regex(env_name)


def _is_hwnd_alive(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsWindow(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


def close_cloud_shell_windows(env_name: str, timeout_sec: float = 5.0) -> int:
    """仅关闭当前环境对应的 DeltaForce CloudShell 外壳窗口（绝不误杀其他 MaaEnd/异环境窗口）。"""
    cls_pat = re.compile(r"^MaaEnd\.CloudShell$")
    win_pat = re.compile(_cloud_shell_window_regex(env_name))
    matched_hwnds: list[int] = []
    for w in Toolkit.find_desktop_windows():
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            matched_hwnds.append(int(w.hwnd))

    if not matched_hwnds:
        return 0

    user32 = ctypes.windll.user32
    wm_close = 0x0010
    pids: set[int] = set()
    for hwnd in matched_hwnds:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value:
            pids.add(int(pid.value))
        user32.PostMessageW(wintypes.HWND(hwnd), wm_close, 0, 0)

    deadline = time.time() + max(1.0, float(timeout_sec))
    while time.time() < deadline:
        if not any(_is_hwnd_alive(h) for h in matched_hwnds):
            return len(matched_hwnds)
        time.sleep(0.2)

    # 若窗口未能通过 WM_CLOSE 及时退出，仅按对应 PID 精确结束进程
    still_alive = [h for h in matched_hwnds if _is_hwnd_alive(h)]
    if still_alive and pids:
        kernel32 = ctypes.windll.kernel32
        process_terminate = 0x0001
        for pid_val in pids:
            handle = kernel32.OpenProcess(process_terminate, False, int(pid_val))
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 0)
                finally:
                    kernel32.CloseHandle(handle)
        time.sleep(0.5)

    return len(matched_hwnds)


def _cdp_page_ready(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        raw = opener.open(f"http://127.0.0.1:{port}/json/list", timeout=1.5).read().decode("utf-8")
        targets = json.loads(raw)
        return any(t.get("type") == "page" and t.get("webSocketDebuggerUrl") for t in targets)
    except Exception:
        return False


def _launch_cloud_shell_process(env_name: str, debug_port: int | None = None) -> None:
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(PROJECT_ROOT / "launch_cloud_shell.py"),
        "--env",
        env_name,
    ]
    if debug_port is not None:
        cmd.extend(["--debug-port", str(debug_port)])
    subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _check_cloud_shell_black_border(controller: Any) -> None:
    """检测高 DPI 缩放错位导致的右下大面积黑边（画面缩在左上 2/3），命中时立即提示用户处理。"""
    try:
        img = controller.post_screencap().wait().get()
        if img is None or getattr(img, "ndim", 0) != 3:
            return
        h, w = img.shape[:2]
        if h < 200 or w < 300:
            return
        tl_mean = float(img[: int(h * 0.55), : int(w * 0.55)].mean())
        right_mean = float(img[:, int(w * 0.78) :].mean())
        bottom_mean = float(img[int(h * 0.78) :, :].mean())
        if tl_mean > 15.0 and right_mean < 3.0 and bottom_mean < 3.0:
            print(
                f"[Runner] ⚠️ 检测到云游戏画面右下角存在大面积纯黑边（分辨率 {w}x{h}，"
                "疑似 Windows 高 DPI 缩放错位导致识别区域偏移）。请关闭并重新打开云游戏外壳；"
                "若仍出现，请右键 cloud-shell\\maaend-cloud.exe → 属性 → 兼容性 → 更改高 DPI 设置 → 勾选「替代高 DPI 缩放行为：应用程序」。"
            )
    except Exception:
        pass


def _connect_controller_with_checks(args: argparse.Namespace) -> Any:
    ctrl_obj = create_controller(args)
    if not ctrl_obj.post_connection().wait().succeeded:
        raise RuntimeError("控制器连接失败")
    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    if ctrl_mode == "cloud" and not args.test_image:
        _check_cloud_shell_black_border(ctrl_obj)
    return ctrl_obj


def create_controller(args: argparse.Namespace):
    if args.test_image:
        ctrl = StaticImageController(Path(args.test_image).resolve())
        ctrl.set_screenshot_target_short_side(720)
        return ctrl

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    should_auto_launch = (
        args.task in AUTO_LAUNCH_TASKS
        and not args.dry_run
        and not getattr(args, "no_auto_launch", False)
    )

    if ctrl_mode == "cdp":
        if not _cdp_page_ready(args.cdp_port) and should_auto_launch:
            print(f"[Runner][{args.env.upper()}] 未检测到 CDP 云游戏外壳 (127.0.0.1:{args.cdp_port})，正在自动启动 (1280x720)...")
            _launch_cloud_shell_process(args.env, debug_port=args.cdp_port)
            deadline = time.time() + 25.0
            while time.time() < deadline:
                if _cdp_page_ready(args.cdp_port):
                    break
                time.sleep(0.5)
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 使用 CDP 控制器连接 127.0.0.1:{args.cdp_port}")
        ctrl = CdpCloudController(host="127.0.0.1", port=args.cdp_port)
    elif ctrl_mode == "cloud":
        win_regex = _cloud_shell_window_regex(args.env)
        try:
            hwnd, cls, title = find_target_hwnd(r"^MaaEnd\.CloudShell$", win_regex)
        except RuntimeError:
            if not should_auto_launch:
                raise
            print(f"[Runner][{args.env.upper()}] 未检测到云游戏外壳窗口，正在自动启动 (1280x720)...")
            _launch_cloud_shell_process(args.env)
            hwnd = cls = title = None
            deadline = time.time() + 25.0
            while time.time() < deadline:
                try:
                    hwnd, cls, title = find_target_hwnd(r"^MaaEnd\.CloudShell$", win_regex)
                    break
                except RuntimeError:
                    time.sleep(0.5)
            if hwnd is None:
                raise RuntimeError("自动启动云游戏外壳超时，请检查 cloud-shell/maaend-cloud.exe 是否正常运行。")
            print(f"[Runner][{args.env.upper()}] 云游戏外壳已启动，等待页面加载...")
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 已匹配云游戏外壳窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.PrintWindow,
            mouse_method=MaaWin32InputMethodEnum.PostMessage,
            keyboard_method=MaaWin32InputMethodEnum.PostMessage,
        )
    else:
        hwnd, cls, title = find_target_hwnd(r"^UnrealWindow$", r"三角洲行动")
        print(f"[Runner][{args.env.upper()}] 已匹配本地游戏窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window,
            mouse_method=MaaWin32InputMethodEnum.Seize,
            keyboard_method=MaaWin32InputMethodEnum.Seize,
        )

    ctrl.set_screenshot_target_short_side(720)
    return ctrl


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="DeltaForceMaa (MaaFramework) 命令行运行器（支持 prod / dev 隔离）")
    parser.add_argument(
        "--env",
        choices=["prod", "dev"],
        default="prod",
        help="运行环境：prod=生产(Win32后台 + debug/prod), dev=开发(默认CDP 9229 + debug/dev + save_draw)",
    )
    parser.add_argument(
        "--controller",
        choices=["cloud", "cdp", "native"],
        default=None,
        help="控制器类型（留空则 prod 默认 cloud，dev 默认 cdp）",
    )
    parser.add_argument("--cdp-port", type=int, default=9229, help="CDP 调试端口 (默认: 9229)")
    parser.add_argument(
        "--task",
        default="BlackSiteAutoCraftEntry",
        help=(
            "要执行的 Pipeline 入口节点 (默认: BlackSiteAutoCraftEntry；"
            "可选 CloudStartEntry / EnterBlackSiteEntry / BlackSiteFetchProfitsEntry / "
            "BlackSiteProfitCraftEntry / BlackSiteProfitLoopEntry / BlackSiteCraftLoopEntry)"
        ),
    )
    parser.add_argument("--profit", action="store_true", help="开启联机每小时最高利润方案（自动拉取 moligod 实时行情）")
    parser.add_argument("--level", default="all", help="联机收益折算的制造台等级: all / 1 / 2 / 3 (默认: all)")
    parser.add_argument("--sync-user-config", action="store_true", help="配合 BlackSiteFetchProfitsEntry 将 Top1 同步写入 user_config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="仅识别状态，不执行点击与制造")
    parser.add_argument("--loop", action="store_true", help="持续循环挂机模式（含后台保活）")
    parser.add_argument("--keepalive", type=int, default=180, help="云游戏保活间隔秒数 (默认: 180)")
    parser.add_argument("--no-auto-exit", action="store_true", help="循环等待期间不自动退出云游戏（保持在线保活）")
    parser.add_argument("--no-auto-launch", action="store_true", help="未检测到云游戏外壳时不自动拉起浏览器")
    parser.add_argument("--save-draw", action="store_true", help="强制开启 MaaFramework 识别可视化调试图")
    parser.add_argument("--no-save-draw", action="store_true", help="强制关闭识别可视化调试图")
    parser.add_argument("--test-image", default="", help="使用本地静态截图离线验证 Pipeline 与 OCR")
    args = parser.parse_args()
    os.environ["MAADF_ENV"] = args.env

    log_dir = PROJECT_ROOT / "debug" / args.env
    log_dir.mkdir(parents=True, exist_ok=True)

    try:
        Toolkit.init_option(str(PROJECT_ROOT))
    except (FileNotFoundError, OSError) as exc:
        toolkit_dll = PROJECT_ROOT / "runtime" / "Lib" / "site-packages" / "maa" / "bin" / "MaaToolkit.dll"
        if (PROJECT_ROOT / "runtime").is_dir() and not toolkit_dll.is_file():
            print(
                "[Runner] ❌ 缺失核心组件 MaaToolkit.dll，可能已被杀毒软件（Windows Defender / 360 / 火绒等）误隔离。"
                "请将本程序目录加入杀软信任区后重新解压或安装。"
            )
        else:
            print(
                f"[Runner] ❌ 加载底层核心组件失败（{exc}）：通常为系统缺少或版本过旧的 "
                "Microsoft Visual C++ 2015-2022 (x64) 运行库所致，"
                "请安装 https://aka.ms/vs/17/release/vc_redist.x64.exe 后重启软件重试。"
            )
        return 1
    Tasker.set_log_dir(str(log_dir))
    save_draw = (args.env == "dev" or args.save_draw) and not args.no_save_draw
    Tasker.set_save_draw(save_draw)
    Tasker.set_save_on_error(True)

    orchestrator = BlackSiteCraftOrchestrator()
    resource = Resource()
    resource.register_custom_action("BlackSiteFetchProfitsAction", BlackSiteFetchProfitsAction())
    resource.register_custom_action("BlackSiteCraftOrchestrator", orchestrator)

    print(f"[Runner][{args.env.upper()}] 日志目录: {log_dir} | save_draw={save_draw}")
    print(f"[Runner][{args.env.upper()}] 加载资源包: {RESOURCE_DIR}")
    if not resource.post_bundle(str(RESOURCE_DIR)).wait().succeeded:
        raise RuntimeError(f"加载资源包失败: {RESOURCE_DIR}")
    print(f"[Runner][{args.env.upper()}] 资源加载完成，已加载节点数: {len(resource.node_list)}")

    stop_requested = False

    def _on_stop_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _on_stop_signal)
            except Exception:
                pass

    def _connect_and_bind(tasker_obj: Tasker, *, max_attempts: int = 1) -> Any:
        last_exc: Exception | None = None
        for attempt in range(1, max(1, int(max_attempts)) + 1):
            try:
                ctrl_obj = _connect_controller_with_checks(args)
                if not tasker_obj.bind(resource, ctrl_obj):
                    raise RuntimeError("Tasker 绑定 Resource/Controller 失败")
                return ctrl_obj
            except Exception as exc:
                last_exc = exc
                if attempt >= max_attempts or stop_requested:
                    raise
                print(
                    f"[Runner][{args.env.upper()}] ⚠️ 重连外壳失败（第 {attempt}/{max_attempts} 次）: {exc}，5 秒后重试..."
                )
                close_cloud_shell_windows(args.env)
                for _ in range(5):
                    if stop_requested:
                        raise
                    time.sleep(1)
        raise last_exc or RuntimeError("控制器连接失败")

    tasker = Tasker()
    controller = _connect_and_bind(tasker)

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    is_craft_task = args.task in (
        "BlackSiteAutoCraftEntry",
        "BlackSiteCraftLoopEntry",
        "BlackSiteProfitCraftEntry",
        "BlackSiteProfitLoopEntry",
    )
    use_profit = bool(args.profit or args.task in ("BlackSiteProfitCraftEntry", "BlackSiteProfitLoopEntry"))
    is_loop = bool(args.loop or args.task in ("BlackSiteCraftLoopEntry", "BlackSiteProfitLoopEntry"))
    runner_managed_cloud_loop = (
        is_craft_task
        and is_loop
        and not args.dry_run
        and not args.test_image
        and ctrl_mode in ("cloud", "cdp")
    )

    def _build_override(cycle_idx: int) -> dict[str, Any]:
        override: dict[str, Any] = {}
        if args.task == "BlackSiteFetchProfitsEntry":
            override[args.task] = {
                "custom_action_param": {
                    "level": args.level,
                    "top_n": 5,
                    "min_hourly_profit": 0,
                    "sync_user_config": bool(args.sync_user_config),
                }
            }
        elif is_craft_task:
            cap_param: dict[str, Any] = {
                "dry_run": bool(args.dry_run or bool(args.test_image)),
                "loop": is_loop and not args.dry_run and not args.test_image,
                "use_profit_plan": use_profit,
                "refresh_profit": use_profit,
                "profit_level": args.level,
                "profit_top_n": 5,
                "profit_min_hourly": 0,
                "keepalive_interval": int(args.keepalive),
                "cycle_idx": int(cycle_idx),
                "runner_handles_shell_sleep": runner_managed_cloud_loop,
            }
            if args.no_auto_exit or ctrl_mode == "native":
                cap_param["auto_exit_cloud_on_wait"] = False
            override[args.task] = {"custom_action_param": cap_param}
        return override

    cycle_idx = 0
    consecutive_rebinds = 0
    max_consecutive_rebinds = 5

    while not stop_requested:
        pipeline_override = _build_override(cycle_idx)
        orchestrator.last_sleep_request = None
        print(f"[Runner][{args.env.upper()}] 开始执行任务: {args.task} (override={pipeline_override})")
        job = tasker.post_task(args.task, pipeline_override)
        detail = job.wait().get()

        req = orchestrator.last_sleep_request if runner_managed_cloud_loop else None
        if not req:
            print(
                f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
                f"task_id={getattr(detail, 'task_id', None)}"
            )
            return 0 if job.succeeded else 1

        action = req.get("action")
        cycle_idx = int(req.get("cycle_idx", cycle_idx))

        if action == "close_shell_and_sleep":
            consecutive_rebinds = 0
            sleep_sec = max(1, int(req.get("sleep_sec", 60)))
            lead_sec = int(req.get("wake_lead", 150))
            closed = close_cloud_shell_windows(args.env)
            wake_at = datetime.now() + timedelta(seconds=sleep_sec)
            h, rem = divmod(sleep_sec, 3600)
            m, s = divmod(rem, 60)
            if closed > 0:
                print(
                    f"[MaaCraft] 已退出云游戏并关闭外壳省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            else:
                print(
                    f"[MaaCraft] 已退出云游戏省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            for _ in range(sleep_sec):
                if stop_requested:
                    print("[Runner] 休眠期间收到停止信号，退出循环")
                    return 0
                time.sleep(1)

            if stop_requested:
                return 0
            print(f"[Runner][{args.env.upper()}] 休眠结束，正在自动唤醒云游戏外壳并重连...")
            controller = _connect_and_bind(tasker, max_attempts=3)
            continue

        if action == "close_shell_and_stop":
            reason = str(req.get("reason") or "触发账号安全验证")
            close_cloud_shell_windows(args.env)
            print(
                f"[Runner][{args.env.upper()}] 因触发账号安全验证（{reason}）已关闭云游戏外壳并中止任务，"
                "请手动打开云游戏扫码解锁后再重新启动。"
            )
            return 1

        if action == "rebind_shell_and_retry":
            consecutive_rebinds += 1
            reason = str(req.get("reason") or "云游戏窗口已关闭或无法截图")
            if consecutive_rebinds > max_consecutive_rebinds:
                print(
                    f"[Runner][{args.env.upper()}] ❌ 连续 {max_consecutive_rebinds} 次重连云游戏外壳均失败（{reason}），中止任务"
                )
                return 1
            print(
                f"[Runner][{args.env.upper()}] 检测到云游戏外壳失联（{reason}），"
                f"正在自动重新拉起外壳并重连（第 {consecutive_rebinds}/{max_consecutive_rebinds} 次）..."
            )
            # 先尝试清理可能残留的无响应旧外壳，再重新拉起干净实例
            close_cloud_shell_windows(args.env)
            for _ in range(3):
                if stop_requested:
                    return 0
                time.sleep(1)
            controller = _connect_and_bind(tasker, max_attempts=2)
            continue

        print(
            f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
            f"task_id={getattr(detail, 'task_id', None)}"
        )
        return 0 if job.succeeded else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
