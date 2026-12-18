from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThread, QTimer, Signal
from PySide6.QtGui import QImage
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq

from agent.craft_service import (
    DEPARTMENTS,
    DEPARTMENT_LABELS,
    PROJECT_ROOT,
    USER_CONFIG_PATH,
    load_static_config,
    load_user_config,
)
from agent.profit_service import (
    PROFIT_EXCLUDE_PATH,
    PROFIT_PLAN_PATH,
    add_persisted_exclude,
    fetch_best_hourly_plan,
    load_cached_profit_plan,
    load_persisted_excludes,
    sync_plan_to_user_config,
)
from agent.updater import UpdateInfo, check_for_updates, get_current_version
from gui.log_formatter import LogEntry, format_log_entry
from launch_cloud_shell import (
    WEBVIEW2_DOWNLOAD_URL,
    build_webhook_payload,
    close_instance_cloud_shell,
    cloud_shell_window_regex,
    detect_dead_local_system_proxy,
    is_webview2_installed,
)


GUI_SETTINGS_PATH = PROJECT_ROOT / "config" / "gui_settings.json"
STASH_ALERT_PATH = PROJECT_ROOT / "config" / "stash_alert.json"
BENCH_STATE_PATH = PROJECT_ROOT / "config" / "bench_state.json"
RELEASE_MODE_PATH = PROJECT_ROOT / "config" / "release_mode.json"
GUI_SESSION_LOG_PATH = PROJECT_ROOT / "debug" / "gui_session.log"
_GUI_SESSION_ROTATE_BYTES = 2 * 1024 * 1024
_GUI_SESSION_KEEP_BYTES = 1024 * 1024
STUCK_IDLE_LIMIT_SEC = 600
STUCK_AUTO_RESTART_MAX = 3
STUCK_AUTO_RESTART_DELAY_MS = 5000
STUCK_AUTO_RESTART_STABLE_SEC = 1800
_RE_LOG_SPAM_SIG = re.compile(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\]\[[A-Z]{3}\]\[Px\d+\]\[Tx\d+\]")


def load_release_info() -> tuple[bool, str]:
    """检测是否为正式发布包（存在 config/release_mode.json 且 release=true）。"""
    if not RELEASE_MODE_PATH.is_file():
        return False, "dev"
    try:
        data = json.loads(RELEASE_MODE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("release"):
            return True, str(data.get("version") or "1.0.0")
    except Exception:
        pass
    return False, "dev"

PREVIEW_REFRESH_PRESETS: tuple[tuple[int, str], ...] = (
    (333, "每 1/3 秒（实时）"),
    (1000, "每秒 1 次"),
    (5000, "每 5 秒 1 次"),
    (10000, "每 10 秒 1 次"),
)
_PREVIEW_PRESET_MS_SET = {ms for ms, _ in PREVIEW_REFRESH_PRESETS}


def normalize_preview_interval_ms(gui_settings: dict[str, Any]) -> int:
    """将配置中的预览间隔规范到合法预设毫秒值（兼容旧版秒级 preview_refresh_interval）。"""
    raw_ms = gui_settings.get("preview_refresh_interval_ms")
    if isinstance(raw_ms, (int, float)) and int(raw_ms) in _PREVIEW_PRESET_MS_SET:
        return int(raw_ms)
    raw_sec = gui_settings.get("preview_refresh_interval")
    if isinstance(raw_sec, (int, float)) and raw_sec > 0:
        ms_val = int(round(float(raw_sec) * 1000))
        # 映射到最接近的预设项
        return min((ms for ms, _ in PREVIEW_REFRESH_PRESETS), key=lambda p: abs(p - ms_val))
    return 5000


DEFAULT_GUI_SETTINGS: dict[str, Any] = {
    "env": "prod",
    "controller": "auto",
    "cdp_port": 9229,
    "plan_mode": "queue",
    "profit_level": "all",
    "save_draw": False,
    "theme": "dark",
    "accent_color": "#00C896",
    "close_action": "ask",  # ask | tray | exit
    "preview_auto_refresh": False,
    "preview_refresh_interval_ms": 5000,
    "auto_check_update": True,
    "update_mirror_mode": "auto",  # auto | direct | custom
    "update_mirror_url": "",
    "onboarding_completed": False,
}


@dataclass
class BenchState:
    dep: str
    status: str = "unknown"  # unknown | crafting | idle | completed | stash_full
    remaining_sec: int = 0
    finish_ts: float = 0.0
    item_name: str = ""
    note: str = ""


class CloudShellLaunchWorker(QThread):
    """异步启动云游戏外壳并校验窗口是否真正拉起，避免进程闪退/缺 WebView2 时误报“已启动”。"""

    succeeded = Signal(int, str)  # hwnd, warning_msg
    failed = Signal(str)

    def __init__(self, env_name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.env_name = env_name

    def run(self) -> None:
        if not is_webview2_installed():
            self.failed.emit(
                "未检测到 Microsoft Edge WebView2 Runtime，云游戏外壳无法启动。"
                f"请先下载安装：{WEBVIEW2_DOWNLOAD_URL}"
            )
            return

        dead_proxy = detect_dead_local_system_proxy()
        warn_msg = (
            f"检测到本机残留失效系统代理 ({dead_proxy})，已自动为云游戏外壳绕过失效代理防白屏"
            if dead_proxy
            else ""
        )

        # 若目标窗口已存在，直接复用并置前
        existing_hwnd = _find_preview_hwnd(self.env_name, "cloud")
        if existing_hwnd:
            try:
                user32 = ctypes.windll.user32
                if user32.IsIconic(existing_hwnd):
                    user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(existing_hwnd)
            except Exception:
                pass
            self.succeeded.emit(existing_hwnd, warn_msg)
            return

        cmd = [_resolve_python_exe(), "-X", "utf8", str(PROJECT_ROOT / "launch_cloud_shell.py"), "--env", self.env_name]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.failed.emit(f"无法启动外壳进程: {exc}")
            return

        deadline = time.time() + 10.0
        while time.time() < deadline:
            hwnd = _find_preview_hwnd(self.env_name, "cloud")
            if hwnd:
                self.succeeded.emit(hwnd, warn_msg)
                return
            rc = proc.poll()
            if rc is not None and rc != 0:
                out_raw = b""
                try:
                    if proc.stdout:
                        out_raw = proc.stdout.read() or b""
                except Exception:
                    pass
                detail = _decode_bytes_line(out_raw).strip()
                self.failed.emit(detail or f"云游戏外壳异常退出 (exit={rc})，请检查是否被杀毒软件拦截或缺少 WebView2 Runtime。")
                return
            time.sleep(0.25)

        self.failed.emit(
            "已执行启动命令但 10 秒内未检测到云游戏外壳窗口，请检查 cloud-shell/maaend-cloud.exe "
            "是否被杀毒软件拦截，或确认已安装 Microsoft Edge WebView2 Runtime。"
        )


class ProfitFetchWorker(QThread):
    finished_plan = Signal(dict)
    failed = Signal(str)

    def __init__(self, level: str = "all", top_n: int = 15, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.level = level
        self.top_n = top_n

    def run(self) -> None:
        try:
            plan = fetch_best_hourly_plan(level=self.level, top_n=self.top_n)
            self.finished_plan.emit(plan)
        except Exception as exc:
            self.failed.emit(str(exc))


def _resolve_python_exe() -> str:
    """即使 GUI 通过 pythonw.exe 启动，子进程也优先使用带标准输出管道的 python.exe。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def _decode_bytes_line(raw: bytes) -> str:
    """优先按 UTF-8 解码，若遇到 Windows 原生 GBK/GB18030 输出则自动回退。"""
    raw = raw.rstrip(b"\r\n")
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _utf8_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _find_preview_hwnd(env_name: str, controller: str) -> int:
    """使用 Win32 EnumWindows 极速定位当前目标云游戏/本地客户端窗口句柄。"""
    user32 = ctypes.windll.user32
    if controller == "native":
        cls_pat = re.compile(r"^UnrealWindow$")
        title_pat = re.compile(r"三角洲行动")
    else:
        cls_pat = re.compile(r"^MaaEnd\.CloudShell$")
        title_pat = re.compile(cloud_shell_window_regex(env_name))

    found = 0
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        if cls_pat.search(cls_buf.value) and title_pat.search(title_buf.value):
            found = int(hwnd)
            return False
        return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    return found


def _capture_hwnd_to_qimage(hwnd: int) -> QImage | None:
    """使用 Win32 PrintWindow(PW_RENDERFULLCONTENT) 毫秒级后台内存抓帧（零子进程、零写盘、无 GDI 泄漏）。"""
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if user32.IsIconic(hwnd):
        return None

    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w < 64 or h < 64:
        return None

    hwnd_dc = user32.GetDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = 0
    bmp = 0
    old_obj = 0
    try:
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
        if not bmp:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)

        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3；兼容 WebView2 硬件合成内容
        ok = user32.PrintWindow(hwnd, mem_dc, 3)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 顶向下扫描，避免图像倒置
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None

        # .copy() 深拷贝脱离临时 buffer 生命周期，确保跨线程安全传递到主线程 UI
        img = QImage(buf.raw, w, h, w * 4, QImage.Format.Format_RGB32).copy()
        return img if not img.isNull() else None
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hwnd_dc:
            user32.ReleaseDC(hwnd, hwnd_dc)


class FastPreviewWorker(QThread):
    """用于自动实时预览的进程内极速内存抓帧线程（支持 3 FPS / 333ms 实时更新且零磁盘写入）。"""

    frame_ready = Signal(object)  # QImage
    failed = Signal(str)

    def __init__(self, env_name: str, controller: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller

    def run(self) -> None:
        try:
            hwnd = _find_preview_hwnd(self.env_name, self.controller)
            if not hwnd:
                self.failed.emit("未检测到目标窗口")
                return
            img = _capture_hwnd_to_qimage(hwnd)
            if img is None:
                self.failed.emit("后台抓帧失败")
                return
            self.frame_ready.emit(img)
        except Exception as exc:
            self.failed.emit(str(exc))


class CaptureWorker(QThread):
    captured = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        env_name: str,
        controller: str,
        cdp_port: int,
        parent: QObject | None = None,
        tag: str = "gui_snap",
    ) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller
        self.cdp_port = cdp_port
        self.tag = tag

    def run(self) -> None:
        try:
            cmd = [
                _resolve_python_exe(),
                "-X",
                "utf8",
                str(PROJECT_ROOT / "capture_screen.py"),
                self.tag,
                "--env",
                self.env_name,
                "--no-ocr",
            ]
            if self.controller != "auto":
                cmd.extend(["--controller", self.controller])
            if self.cdp_port:
                cmd.extend(["--cdp-port", str(self.cdp_port)])
            proc = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                capture_output=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                raw_err = proc.stderr or proc.stdout or b""
                lines = [_decode_bytes_line(l) for l in raw_err.splitlines() if l.strip()]
                self.failed.emit(lines[-1] if lines else f"截图失败 (exit={proc.returncode})")
                return
            latest = self._latest_path()
            if latest.is_file():
                emit_path = str(latest)
                if self.tag != "gui_snap":
                    out_text = proc.stdout.decode("utf-8", errors="replace")
                    m = re.search(r"截图成功\s*\([^)]*\):\s*(.+?)\s*$", out_text, re.M)
                    if m and Path(m.group(1).strip()).is_file():
                        emit_path = m.group(1).strip()
                self.captured.emit(emit_path)
            else:
                self.failed.emit("未生成最新截图文件")
        except Exception as exc:
            self.failed.emit(str(exc))

    def _latest_path(self) -> Path:
        if self.env_name == "dev":
            return PROJECT_ROOT / "captures" / "dev" / "latest.png"
        return PROJECT_ROOT / "captures" / "latest.png"


class WebhookTestWorker(QThread):
    """通用 Webhook 推送：测试通知与实例动作通知共用同一套 payload。"""
    done = Signal(bool, str)

    def __init__(
        self,
        webhook_url: str,
        title: str,
        msg: str,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.webhook_url = webhook_url.strip()
        self.title = title
        self.msg = msg

    def run(self) -> None:
        if not self.webhook_url:
            self.done.emit(False, "请先填写 Webhook 地址")
            return
        try:
            body = json.dumps(
                build_webhook_payload(self.title, self.msg), ensure_ascii=False
            ).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
            self.done.emit(True, "通知发送成功")
        except Exception as exc:
            self.done.emit(False, f"发送失败: {exc}")


class UpdateCheckWorker(QThread):
    found_info = Signal(object, bool)  # UpdateInfo, manual
    failed = Signal(str, bool)  # error, manual

    def __init__(
        self,
        manual: bool = False,
        mirror_mode: str = "auto",
        custom_mirror: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.manual = manual
        self.mirror_mode = mirror_mode
        self.custom_mirror = custom_mirror

    def run(self) -> None:
        try:
            info = check_for_updates(
                mirror_mode=self.mirror_mode,
                custom_mirror=self.custom_mirror,
            )
            self.found_info.emit(info, self.manual)
        except Exception as exc:
            self.failed.emit(str(exc), self.manual)


class AppState(QObject):
    """全局业务状态与进程编排中心。"""

    log_received = Signal(str)
    log_entry_received = Signal(object)  # LogEntry
    task_state_changed = Signal(bool, str)  # running, task_label
    benches_updated = Signal()
    profit_plan_updated = Signal(dict)
    excludes_updated = Signal(dict)
    stash_alert_updated = Signal(dict)
    screenshot_updated = Signal(str)
    screenshot_image_updated = Signal(object)  # QImage (实时内存预览帧，零写盘)
    settings_updated = Signal(dict)
    toast_requested = Signal(str, str, str)  # level(info|success|warning|error), title, content
    update_check_finished = Signal(object, bool)  # UpdateInfo, manual
    update_check_failed = Signal(str, bool)  # err, manual
    stuck_capture_done = Signal(int, bool)  # token, ok

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.is_release_mode, self.app_version = load_release_info()
        self.current_version: str = get_current_version()
        self.latest_update_info: UpdateInfo | None = None
        self._update_checking: bool = False
        self.static_cfg = load_static_config()
        self.gui_settings = self._load_gui_settings()
        self.profit_plan: dict[str, Any] = load_cached_profit_plan() or {}
        self.excludes: dict[str, dict[str, Any]] = load_persisted_excludes()
        self.stash_alert: dict[str, Any] = self._load_stash_alert()
        self.benches: dict[str, BenchState] = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}

        self._runner_proc: QProcess | None = None
        self._current_task_name: str = ""
        self._current_task_label: str = ""
        self._current_task_dry_run: bool = False
        self._stdout_buf: bytes = b""
        self._last_capture_mtime: float = 0.0
        self._last_alert_mtime: float = 0.0
        self._last_bench_mtime: float = 0.0
        self._capture_in_flight: bool = False
        self._cloud_sleeping_until: str = ""
        self._stuck_armed: bool = False
        self._stuck_suspended: bool = False
        self._stuck_last_crafting: dict[str, float] = {}
        self._stuck_armed_at: float = 0.0
        self._stuck_started_at: float = 0.0
        self._stuck_auto_attempts: int = 0
        self._stuck_auto_task_name: str = ""
        self._stuck_auto_task_label: str = ""
        self._stuck_auto_task_dry_run: bool = False
        self._stuck_auto_pending_restart: bool = False
        self._stuck_give_up_in_progress: bool = False
        self._stuck_after_capture: str = ""
        self._stuck_capture_token: int = 0
        self._window_visible: bool = True
        self._workers: list[QThread] = []
        self._raw_log_history: list[str] = []
        self._last_log_spam_sig: str = ""
        self._log_spam_repeat_count: int = 0
        self._append_session_log_file(f"\n--- GUI 会话启动 ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ---")

        self._load_bench_state()
        self.log_received.connect(self._on_raw_log_received)
        self.stuck_capture_done.connect(self._on_stuck_capture_done)

        # 1 秒心跳：驱动制造倒计时递减 + 监听截图/满仓告警文件更新
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_second_tick)
        self._tick_timer.start()

        # 实时画面预览自动刷新定时器（可选，最小化到托盘时自动暂停）
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._on_preview_timer_tick)
        self._sync_preview_timer()

        self._poll_files(force=True)

    # ---------- 设置与配置读写 ----------

    def _load_gui_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_GUI_SETTINGS)
        if GUI_SETTINGS_PATH.is_file():
            try:
                data = json.loads(GUI_SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except Exception:
                pass
        if self.is_release_mode:
            merged["env"] = "prod"
            merged["save_draw"] = False
            if merged.get("controller") == "cdp":
                merged["controller"] = "auto"
        return merged

    def save_gui_settings(self, updates: dict[str, Any]) -> None:
        self.gui_settings.update(updates)
        if self.is_release_mode:
            self.gui_settings["env"] = "prod"
            self.gui_settings["save_draw"] = False
            if self.gui_settings.get("controller") == "cdp":
                self.gui_settings["controller"] = "auto"
        GUI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        GUI_SETTINGS_PATH.write_text(
            json.dumps(self.gui_settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.settings_updated.emit(dict(self.gui_settings))
        self._sync_preview_timer()
        self._poll_files(force=True)

    def get_user_config(self) -> dict[str, Any]:
        return load_user_config()

    def save_user_config_fields(self, updates: dict[str, Any]) -> None:
        ryaml = YAML()
        ryaml.indent(mapping=2, sequence=4, offset=2)
        ryaml.preserve_quotes = True
        ryaml.width = 120
        with USER_CONFIG_PATH.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f) or {}
        for k, v in updates.items():
            ucfg[k] = v
        with USER_CONFIG_PATH.open("w", encoding="utf-8") as f:
            ryaml.dump(ucfg, f)

    def save_department_queues(self, queues: dict[str, list[tuple[str, int]]]) -> None:
        ryaml = YAML()
        ryaml.indent(mapping=2, sequence=4, offset=2)
        ryaml.preserve_quotes = True
        ryaml.width = 120
        with USER_CONFIG_PATH.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f) or {}
        for dep in DEPARTMENTS:
            entries = queues.get(dep) or []
            if not entries:
                ucfg[dep] = None
                continue
            seq = CommentedSeq()
            for name, qty in entries:
                row = CommentedSeq([str(name), int(qty)])
                row.fa.set_flow_style()
                seq.append(row)
            ucfg[dep] = seq
        with USER_CONFIG_PATH.open("w", encoding="utf-8") as f:
            ryaml.dump(ucfg, f)
        self.toast_requested.emit("success", "队列已保存", f"{len(DEPARTMENTS)} 个部门的静态制造队列已写入 user_config.yaml")

    # ---------- 收益与排除管理 ----------

    def refresh_profit_plan(self, level: str | None = None, top_n: int = 15) -> None:
        lvl = level or str(self.gui_settings.get("profit_level", "all"))
        worker = ProfitFetchWorker(level=lvl, top_n=top_n, parent=self)
        self._track_worker(worker)

        def on_ok(plan: dict[str, Any]) -> None:
            self.profit_plan = plan
            self.excludes = load_persisted_excludes()
            self.profit_plan_updated.emit(plan)
            self.excludes_updated.emit(self.excludes)
            self.benches_updated.emit()
            self.toast_requested.emit(
                "success",
                "行情已更新",
                f"已获取最新 moligod 特勤处收益快照 ({plan.get('generated_at_text', '--')})",
            )

        def on_err(err: str) -> None:
            self.toast_requested.emit("error", "拉取收益失败", err)

        worker.finished_plan.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def sync_top1_to_queue(self) -> None:
        if not self.profit_plan:
            self.toast_requested.emit("warning", "暂无行情数据", "请先点击刷新行情")
            return
        try:
            sync_plan_to_user_config(self.profit_plan)
            self.toast_requested.emit("success", "已同步到静态队列", "已将各部门每小时利润第 1 名写入 user_config.yaml")
        except Exception as exc:
            self.toast_requested.emit("error", "同步失败", str(exc))

    def add_exclude_item(self, item_name: str, dep: str = "", reason: str = "手动排除") -> None:
        add_persisted_exclude(item_name, dep=dep, reason=reason)
        self.excludes = load_persisted_excludes()
        self.excludes_updated.emit(self.excludes)
        self.toast_requested.emit("info", "已加入排除列表", f"后续联机利润规划将自动跳过 {item_name}")

    def remove_exclude_item(self, item_name: str) -> None:
        items = load_persisted_excludes()
        if item_name in items:
            del items[item_name]
            payload = {
                "description": "自动记录的存在制造门槛/未解锁/人工排除的特勤处物品，联机获取收益方案时自动跳过。",
                "items": items,
            }
            PROFIT_EXCLUDE_PATH.parent.mkdir(parents=True, exist_ok=True)
            PROFIT_EXCLUDE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self.excludes = items
            self.excludes_updated.emit(self.excludes)
            self.toast_requested.emit("success", "已移出排除列表", f"已恢复 {item_name}，可重新刷新行情生效")

    # ---------- 满仓告警 ----------

    def _load_stash_alert(self) -> dict[str, Any]:
        if not STASH_ALERT_PATH.is_file():
            return {}
        try:
            data = json.loads(STASH_ALERT_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def clear_stash_alert(self) -> None:
        if STASH_ALERT_PATH.is_file():
            STASH_ALERT_PATH.unlink(missing_ok=True)
        self.stash_alert = {}
        self._last_alert_mtime = 0.0
        for b in self.benches.values():
            if b.status == "stash_full":
                b.status = "completed"
        self.stash_alert_updated.emit({})
        self.benches_updated.emit()
        self.toast_requested.emit("success", "已清除满仓告警", "清理仓库后可点击单次收菜继续领取")

    # ---------- 云游戏外壳与截图 ----------

    def launch_cloud_shell(self, env_name: str | None = None) -> None:
        env = "prod" if self.is_release_mode else (env_name or str(self.gui_settings.get("env", "prod")))
        tag = "" if self.is_release_mode else f" ({env.upper()})"
        self.log_received.emit(f"[GUI] 正在启动云游戏外壳{tag}...")
        worker = CloudShellLaunchWorker(env, parent=self)
        self._track_worker(worker)

        def on_ok(_hwnd: int, warn_msg: str) -> None:
            if warn_msg:
                self.log_received.emit(f"[GUI] ⚠️ {warn_msg}")
            self.log_received.emit(f"[GUI] 已启动云游戏外壳{tag}")
            self.toast_requested.emit(
                "success",
                f"已启动云游戏外壳{tag}",
                warn_msg or "浏览器窗口已就绪，如已登录可直接点击自动进特勤处或启动挂机",
            )

        def on_err(err: str) -> None:
            self.log_received.emit(f"[GUI] ❌ 启动云游戏外壳失败: {err}")
            self.toast_requested.emit("error", "启动云游戏外壳失败", err)

        worker.succeeded.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        self._sync_preview_timer()

    def _sync_preview_timer(self) -> None:
        enabled = bool(self.gui_settings.get("preview_auto_refresh", False))
        interval_ms = normalize_preview_interval_ms(self.gui_settings)
        self._preview_timer.setInterval(interval_ms)
        if enabled and self._window_visible:
            if not self._preview_timer.isActive():
                self._preview_timer.start()
        else:
            if self._preview_timer.isActive():
                self._preview_timer.stop()

    def _on_preview_timer_tick(self) -> None:
        if not self._window_visible or self._capture_in_flight:
            return
        self.capture_preview_frame()

    def capture_preview_frame(self) -> None:
        """极速内存抓帧，专为自动刷新预览设计（支持 1/3 秒实时刷新，不写盘、不启子进程）。"""
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        worker = FastPreviewWorker(env, ctrl, parent=self)
        self._track_worker(worker)

        def on_frame(img: QImage) -> None:
            self._capture_in_flight = False
            self.screenshot_image_updated.emit(img)

        def on_err(_err: str) -> None:
            self._capture_in_flight = False

        worker.frame_ready.connect(on_frame)
        worker.failed.connect(on_err)
        worker.start()

    def capture_now(self, *, silent: bool = False) -> None:
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        port = int(self.gui_settings.get("cdp_port", 9229))
        worker = CaptureWorker(env, ctrl, port, parent=self)
        self._track_worker(worker)

        def on_ok(path: str) -> None:
            self._capture_in_flight = False
            self.screenshot_updated.emit(path)
            if not silent:
                self.log_received.emit(f"[GUI] 已刷新实时截图: {path}")

        def on_err(err: str) -> None:
            self._capture_in_flight = False
            if not silent:
                if self.is_running and self._cloud_sleeping_until and "未找到目标窗口" in err:
                    msg = f"当前处于省时长休眠中，云游戏外壳已自动关闭，将在 {self._cloud_sleeping_until} 自动唤醒"
                    self.toast_requested.emit("info", "云游戏省时长休眠中", msg)
                    self.log_received.emit(f"[GUI] {msg}")
                    return
                self.toast_requested.emit("warning", "截图失败", err)
                self.log_received.emit(f"[GUI] ⚠️ 截图失败: {err}")

        worker.captured.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def test_webhook(self, url: str) -> None:
        msg = f"[DeltaForceMaa 测试通知] 满仓告警 Webhook 连通正常 ({datetime.now().strftime('%H:%M:%S')})"
        worker = WebhookTestWorker(url, "三角洲特勤处测试通知", msg, parent=self)
        self._track_worker(worker)

        def on_done(ok: bool, msg: str) -> None:
            self.toast_requested.emit("success" if ok else "error", "Webhook 测试", msg)

        worker.done.connect(on_done)
        worker.start()

    def notify_instance_action(self, action: str) -> None:
        """推送实例动作（启动/停止循环），目录名由统一 payload 封装注入。"""
        url = str(self.get_user_config().get("notify_webhook_url") or "").strip()
        if not url:
            return
        msg = f"{action} ({datetime.now().strftime('%H:%M:%S')})"
        worker = WebhookTestWorker(url, "三角洲特勤处", msg, parent=self)
        self._track_worker(worker)
        worker.start()

    # ---------- MaaFramework 任务进程控制 ----------

    @property
    def is_running(self) -> bool:
        return self._runner_proc is not None and self._runner_proc.state() != QProcess.ProcessState.NotRunning

    def start_maa_task(
        self, task_name: str, task_label: str, *, dry_run: bool = False, auto_recover: bool = False
    ) -> None:
        if self.is_running:
            self.toast_requested.emit("warning", "任务正在运行", f"当前正在执行：{self._current_task_label}，请先停止")
            return
        if not auto_recover:
            self._cancel_stuck_auto_recovery()

        env_name = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        cdp_port = int(self.gui_settings.get("cdp_port", 9229))
        level = str(self.gui_settings.get("profit_level", "all"))
        save_draw = bool(self.gui_settings.get("save_draw", False))
        ucfg = self.get_user_config()
        keepalive = int(ucfg.get("cloud_keepalive_interval") or 180)

        args = [
            "-X",
            "utf8",
            "-u",
            str(PROJECT_ROOT / "maa_runner.py"),
            "--env",
            env_name,
            "--task",
            task_name,
            "--level",
            level,
            "--keepalive",
            str(keepalive),
            "--cdp-port",
            str(cdp_port),
        ]
        if ctrl != "auto":
            args.extend(["--controller", ctrl])
        if dry_run:
            args.append("--dry-run")
        if save_draw:
            args.append("--save-draw")
        else:
            args.append("--no-save-draw")

        proc = QProcess(self)
        proc.setWorkingDirectory(str(PROJECT_ROOT))
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        qenv = QProcessEnvironment.systemEnvironment()
        qenv.insert("PYTHONUTF8", "1")
        qenv.insert("PYTHONIOENCODING", "utf-8")
        qenv.insert("PYTHONUNBUFFERED", "1")
        proc.setProcessEnvironment(qenv)

        proc.readyReadStandardOutput.connect(self._on_proc_output)
        proc.finished.connect(self._on_proc_finished)
        proc.errorOccurred.connect(self._on_proc_error)

        self._runner_proc = proc
        self._current_task_name = task_name
        self._current_task_label = task_label
        self._current_task_dry_run = dry_run
        self._stdout_buf = b""
        self._reset_stuck_watchdog()
        self._stuck_started_at = time.time()

        if self.is_release_mode:
            self.log_received.emit(f"═══ 启动任务 [{task_label}] ═══")
        else:
            self.log_received.emit(f"═══ 启动任务 [{task_label}] ({env_name.upper()} / {task_name}) ═══")
        self.task_state_changed.emit(True, task_label)
        proc.start(_resolve_python_exe(), args)

    def _close_own_cloud_shell(self) -> None:
        """按实例名关闭本账号云游戏外壳，不影响其他多开实例。"""
        env_name = str(self.gui_settings.get("env", "prod"))
        try:
            closed = close_instance_cloud_shell(env_name)
            if closed:
                self.log_received.emit("[GUI] 已关闭本实例云游戏外壳，其他账号窗口不受影响")
        except Exception as exc:
            self.log_received.emit(f"[GUI] 关闭云游戏外壳失败: {exc}")

    def stop_maa_task(self) -> None:
        """停止任务并关闭本账号云游戏外壳，避免无谓消耗云游戏时长。"""
        self._cancel_stuck_auto_recovery()
        was_running = self.is_running and self._runner_proc is not None
        self._reset_stuck_watchdog()
        if was_running:
            # 退出动画期间进程仍在运行，先挂起避免下一拍重新开启监控
            self._stuck_suspended = True
            self.log_received.emit("[GUI] 正在停止当前任务...")
            self._runner_proc.terminate()
            QTimer.singleShot(2500, self._force_kill_if_still_running)
        self._close_own_cloud_shell()
        if was_running:
            self.notify_instance_action("已停止任务（含退出云游戏）")

    def _force_kill_if_still_running(self) -> None:
        if self._runner_proc is not None and self._runner_proc.state() != QProcess.ProcessState.NotRunning:
            self._runner_proc.kill()

    def shutdown(self) -> None:
        """退出软件：停任务并关闭本账号云游戏外壳，不影响其他多开实例。"""
        self.stop_maa_task()

    def _on_proc_output(self) -> None:
        if self._runner_proc is None:
            return
        self._stdout_buf += bytes(self._runner_proc.readAllStandardOutput())
        while b"\n" in self._stdout_buf:
            raw_line, self._stdout_buf = self._stdout_buf.split(b"\n", 1)
            clean = _decode_bytes_line(raw_line)
            if clean:
                self.log_received.emit(clean)
                self._parse_log_line(clean)

    def _on_proc_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        if self._stdout_buf.strip():
            clean = _decode_bytes_line(self._stdout_buf)
            if clean:
                self.log_received.emit(clean)
                self._parse_log_line(clean)
            self._stdout_buf = b""

        label = self._current_task_label
        self._runner_proc = None
        self._current_task_name = ""
        self._current_task_label = ""
        self._current_task_dry_run = False
        self._cloud_sleeping_until = ""
        self._reset_stuck_watchdog()
        self.task_state_changed.emit(False, "")
        self.log_received.emit(f"═══ 任务结束 [{label}] (exit={exit_code}) ═══")

        # 刷新磁盘状态（收益缓存、排除列表、工作台进度、满仓告警）
        cached = load_cached_profit_plan()
        if cached:
            self.profit_plan = cached
            self.profit_plan_updated.emit(cached)
        self.excludes = load_persisted_excludes()
        self.excludes_updated.emit(self.excludes)
        if BENCH_STATE_PATH.is_file():
            self._load_bench_state()
        else:
            for b in self.benches.values():
                if b.status == "claiming":
                    b.status = "completed"
                elif b.status == "starting":
                    b.status = "idle"
        self.benches_updated.emit()
        self._poll_files(force=True)

        auto_restart_pending = self._stuck_auto_pending_restart
        give_up_in_progress = self._stuck_give_up_in_progress
        self._stuck_give_up_in_progress = False
        if auto_restart_pending:
            self.log_received.emit(
                f"[GUI] 任务已退出，{STUCK_AUTO_RESTART_DELAY_MS // 1000} 秒后自动重新启动任务..."
            )
        elif not give_up_in_progress:
            if exit_code == 0:
                self.toast_requested.emit("success", "任务执行完成", f"{label} 已完成")
            else:
                self.toast_requested.emit("warning", "任务已中止或失败", f"{label} 退出码: {exit_code}")
        if auto_restart_pending:
            QTimer.singleShot(STUCK_AUTO_RESTART_DELAY_MS, self._launch_auto_restart)

    def _on_proc_error(self, err: QProcess.ProcessError) -> None:
        if err == QProcess.ProcessError.FailedToStart:
            self.log_received.emit("[GUI] ❌ 无法启动 maa_runner.py 进程")
            self.toast_requested.emit("error", "启动失败", "无法启动 Python 子进程，请检查环境")

    # ---------- 解析 MaaCraft 实时日志更新 4 制造台卡片 ----------

    _RE_BENCH_LINE = re.compile(r"-\s+\S+\((tech|work|medical|armor)\s*\):\s*(.+)")
    _RE_TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
    _RE_CRAFT_START = re.compile(r"开始制造\s+(.+)$")
    _RE_CLOUD_SLEEP_WAKE = re.compile(r"已退出云游戏(?:并关闭外壳)?省时长.*?预计\s+(\d{2}:\d{2}:\d{2})")
    _RE_CLAIM_START = re.compile(r"收取\s+(\S+)\s+完成物品")
    _RE_CLAIM_OK = re.compile(r"(\S+)\s+领取成功")
    _RE_ENTER_CRAFT = re.compile(r"进入\s+(\S+)\s+尝试第\s*\d+\s*候选:\s*(.+?)\s*\(")
    _LABEL_TO_DEP = {label: dep for dep, label in DEPARTMENT_LABELS.items()}

    def _load_bench_state(self) -> None:
        if not BENCH_STATE_PATH.is_file():
            return
        try:
            data = json.loads(BENCH_STATE_PATH.read_text(encoding="utf-8"))
            self._last_bench_mtime = BENCH_STATE_PATH.stat().st_mtime
        except Exception:
            return
        raw_benches = data.get("benches") if isinstance(data, dict) else None
        if not isinstance(raw_benches, dict):
            return
        now = time.time()
        running = self._runner_proc is not None
        for dep in DEPARTMENTS:
            item = raw_benches.get(dep)
            if not isinstance(item, dict):
                continue
            b = self.benches[dep]
            status = str(item.get("status") or "unknown")
            finish_ts = float(item.get("finish_ts") or 0.0)
            note = str(item.get("note") or "")
            if running and (
                (b.status == "starting" and status == "idle")
                or (b.status == "claiming" and status == "completed")
            ):
                continue
            if status == "crafting" and finish_ts > 0:
                rem = int(round(finish_ts - now))
                if rem > 0:
                    b.status = "crafting"
                    b.finish_ts = finish_ts
                    b.remaining_sec = rem
                    b.note = note or "制造中"
                else:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.remaining_sec = 0
                    b.note = "预计已完工，待领取"
            else:
                b.status = status
                b.finish_ts = 0.0
                b.remaining_sec = 0
                b.note = note

    def _save_bench_state(self) -> None:
        try:
            benches_payload: dict[str, dict[str, Any]] = {}
            for dep, b in self.benches.items():
                persisted_status = b.status
                if persisted_status == "claiming":
                    persisted_status = "completed"
                elif persisted_status == "starting":
                    persisted_status = "idle"
                benches_payload[dep] = {
                    "status": persisted_status,
                    "finish_ts": round(b.finish_ts, 3) if persisted_status == "crafting" else 0.0,
                    "note": b.note,
                }
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "benches": benches_payload,
            }
            BENCH_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = BENCH_STATE_PATH.with_name(f"{BENCH_STATE_PATH.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, BENCH_STATE_PATH)
            self._last_bench_mtime = BENCH_STATE_PATH.stat().st_mtime
        except Exception:
            pass

    def _parse_log_line(self, line: str) -> None:
        sm = self._RE_CLOUD_SLEEP_WAKE.search(line)
        if sm:
            self._cloud_sleeping_until = sm.group(1)
            return
        if (
            "休眠结束，正在自动唤醒云游戏外壳" in line
            or "已匹配云游戏外壳窗口" in line
            or "云游戏外壳已启动" in line
        ):
            self._cloud_sleeping_until = ""

        m = self._RE_BENCH_LINE.search(line)
        if m:
            dep = m.group(1)
            rest = m.group(2)
            b = self.benches[dep]
            if "仓库满" in rest:
                b.status = "stash_full"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "仓库空间不足，等待人工清仓"
            elif "空闲中" in rest:
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "当前空闲"
            elif "已完成" in rest:
                b.status = "completed"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已完成，待领取"
            else:
                tm = self._RE_TIME.search(rest)
                if tm:
                    h, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
                    secs = h * 3600 + mm * 60 + ss
                    b.status = "crafting"
                    b.remaining_sec = secs
                    b.finish_ts = time.time() + secs
                    b.note = "制造中"
            self._save_bench_state()
            self.benches_updated.emit()
            return

        if "特勤处满仓告警" in line:
            for dep in DEPARTMENTS:
                if f"({dep})" in line:
                    self.benches[dep].status = "stash_full"
                    self.benches[dep].remaining_sec = 0
                    self.benches[dep].finish_ts = 0.0
                    self.benches[dep].note = "仓库空间不足"
                    self._save_bench_state()
                    self.benches_updated.emit()
                    return

        cm = self._RE_CLAIM_START.search(line)
        if cm:
            dep = self._LABEL_TO_DEP.get(cm.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "claiming"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "正在领取产物..."
                self.benches_updated.emit()
            return

        co = self._RE_CLAIM_OK.search(line)
        if co:
            dep = self._LABEL_TO_DEP.get(co.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已领取，准备制造"
                self._save_bench_state()
                self.benches_updated.emit()
            return

        em = self._RE_ENTER_CRAFT.search(line)
        if em:
            dep = self._LABEL_TO_DEP.get(em.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "starting"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = f"开造中: {em.group(2).strip()}"
                self.benches_updated.emit()
            return

    # ---------- 定时器与文件监听 ----------

    def _reset_stuck_watchdog(self) -> None:
        self._stuck_armed = False
        self._stuck_suspended = False
        self._stuck_last_crafting.clear()
        self._stuck_armed_at = 0.0
        self._stuck_started_at = 0.0

    def _cancel_stuck_auto_recovery(self) -> None:
        self._stuck_auto_pending_restart = False
        self._stuck_give_up_in_progress = False
        self._stuck_after_capture = ""
        self._stuck_auto_attempts = 0
        self._stuck_started_at = 0.0
        self._stuck_auto_task_name = ""
        self._stuck_auto_task_label = ""
        self._stuck_auto_task_dry_run = False
        self._stuck_capture_token += 1

    def _all_benches_crafting(self) -> bool:
        return all(
            self.benches[dep].status == "crafting" and self.benches[dep].remaining_sec > 0
            for dep in DEPARTMENTS
        )

    def _update_stuck_watchdog(self, now: float) -> None:
        if not self.is_running or self._stuck_suspended:
            return
        all_crafting = self._all_benches_crafting()
        if not self._stuck_armed:
            if self._stuck_started_at <= 0:
                return
            if now - self._stuck_started_at < STUCK_IDLE_LIMIT_SEC:
                return
            minutes = STUCK_IDLE_LIMIT_SEC // 60
            if all_crafting:
                self._stuck_armed = True
                self._stuck_armed_at = now
                for dep in DEPARTMENTS:
                    self._stuck_last_crafting[dep] = now
                if self._stuck_auto_attempts > 0:
                    normal_msg = (
                        f"✅ 卡顿自动恢复：第 {self._stuck_auto_attempts} 次自动重开后，"
                        "4 个制造台均已恢复制造倒计时，继续监控"
                    )
                    self.log_received.emit(f"[GUI] {normal_msg}")
                else:
                    normal_msg = (
                        f"✅ 卡顿监控正常：任务启动 {minutes} 分钟后，"
                        "4 个制造台均在制造倒计时中，监控已开启"
                    )
                self.log_received.emit(
                    f"[GUI] 启动 {minutes} 分钟后已开启卡顿倒计时监控（4 个制造台均在倒计时制造中）"
                )
                self.notify_instance_action(normal_msg)
                return
            pending_labels = "、".join(
                DEPARTMENT_LABELS[dep]
                for dep in DEPARTMENTS
                if not (
                    self.benches[dep].status == "crafting"
                    and self.benches[dep].remaining_sec > 0
                )
            )
            prefix = (
                f"第 {self._stuck_auto_attempts} 次自动重开启动"
                if self._stuck_auto_attempts > 0
                else "任务启动"
            )
            self._trigger_stuck_alert(
                f"{prefix}后 {minutes} 分钟，{pending_labels} 仍未进入制造倒计时，可能卡住或停摆"
            )
            return

        if (
            self._stuck_auto_attempts > 0
            and now - self._stuck_armed_at >= STUCK_AUTO_RESTART_STABLE_SEC
        ):
            self._stuck_auto_attempts = 0
            self.log_received.emit("[GUI] 挂机已稳定运行，卡顿自动重开次数已清零")

        newly_stuck: list[str] = []
        for dep in DEPARTMENTS:
            b = self.benches[dep]
            if b.status == "crafting" and b.remaining_sec > 0:
                self._stuck_last_crafting[dep] = now
                continue
            last_ts = self._stuck_last_crafting.get(dep)
            if last_ts is None:
                self._stuck_last_crafting[dep] = now
                continue
            if now - last_ts >= STUCK_IDLE_LIMIT_SEC:
                newly_stuck.append(dep)
        if not newly_stuck:
            return

        labels = "、".join(DEPARTMENT_LABELS[dep] for dep in newly_stuck)
        minutes = STUCK_IDLE_LIMIT_SEC // 60
        self._trigger_stuck_alert(
            f"{labels} 已超过 {minutes} 分钟未出现新的制造倒计时，可能卡住或停摆"
        )

    def _trigger_stuck_alert(self, detail: str) -> None:
        self._stuck_armed = False
        self._stuck_suspended = True
        self._stuck_last_crafting.clear()
        self._stuck_armed_at = 0.0
        if self._stuck_auto_attempts < STUCK_AUTO_RESTART_MAX:
            next_attempt = self._stuck_auto_attempts + 1
            action = "restart"
            action_desc = f"将自动关闭游戏并重开（第 {next_attempt}/{STUCK_AUTO_RESTART_MAX} 次）"
        else:
            action = "give_up"
            action_desc = (
                f"已自动重开 {STUCK_AUTO_RESTART_MAX} 次仍未恢复，将关闭游戏并停止任务，请人工处理"
            )
        self._stuck_capture_token += 1
        token = self._stuck_capture_token
        self._stuck_after_capture = action
        bench_detail = "、".join(
            f"{DEPARTMENT_LABELS[d]}:{self.benches[d].status}/{self.benches[d].note or '-'}"
            for d in DEPARTMENTS
        )
        self.log_received.emit(f"[GUI] 卡顿告警时各台状态: {bench_detail}")
        msg = f"{detail}，已触发自动截图，{action_desc}"
        self.log_received.emit(f"[GUI] ⚠️ 卡顿告警: {msg}")
        self.toast_requested.emit("warning", "检测到制造台卡顿", msg)
        self.capture_stuck_screenshot(
            "stuck",
            on_done=lambda ok: self.stuck_capture_done.emit(token, ok),
        )
        self.notify_instance_action(f"⚠️ 卡顿告警：{msg}")
        self.log_received.emit("[GUI] 卡顿监控已解除，等待自动重开完成后重新开启")

    def _on_stuck_capture_done(self, token: int, _ok: bool) -> None:
        if token != self._stuck_capture_token:
            return
        action = self._stuck_after_capture
        self._stuck_after_capture = ""
        if action == "restart":
            self._begin_auto_restart_stop()
        elif action == "give_up":
            self._give_up_stuck_recovery()

    def _begin_auto_restart_stop(self) -> None:
        if not self.is_running or self._runner_proc is None:
            self.log_received.emit("[GUI] 任务已不在运行，取消本次自动重开")
            self._close_own_cloud_shell()
            attempts = self._stuck_auto_attempts
            self._cancel_stuck_auto_recovery()
            self.notify_instance_action(
                f"⚠️ 卡顿自动重开已取消：任务已不在运行，已关闭游戏（原定第 {attempts + 1}/{STUCK_AUTO_RESTART_MAX} 次）"
            )
            return
        if self._current_task_name:
            self._stuck_auto_task_name = self._current_task_name
            self._stuck_auto_task_label = self._current_task_label
            self._stuck_auto_task_dry_run = self._current_task_dry_run
        if not self._stuck_auto_task_name:
            is_profit = str(self.gui_settings.get("plan_mode", "queue")) == "profit"
            self._stuck_auto_task_name = "BlackSiteProfitLoopEntry" if is_profit else "BlackSiteCraftLoopEntry"
            self._stuck_auto_task_label = "联机最高时薪循环挂机" if is_profit else "静态队列循环挂机"
        self._stuck_auto_attempts += 1
        attempt = self._stuck_auto_attempts
        self._stuck_auto_pending_restart = True
        self._stuck_give_up_in_progress = False
        self.log_received.emit(
            f"[GUI] 第 {attempt}/{STUCK_AUTO_RESTART_MAX} 次自动关闭云游戏并重开："
            "正在停止当前任务并关闭本账号云游戏外壳..."
        )
        self._stop_task_for_stuck_recovery()

    def _stop_task_for_stuck_recovery(self) -> None:
        was_running = self.is_running and self._runner_proc is not None
        self._reset_stuck_watchdog()
        self._stuck_suspended = True
        if was_running:
            self._runner_proc.terminate()
            QTimer.singleShot(2500, self._force_kill_if_still_running)
        self._close_own_cloud_shell()
        if not was_running and self._stuck_auto_pending_restart:
            QTimer.singleShot(STUCK_AUTO_RESTART_DELAY_MS, self._launch_auto_restart)

    def _launch_auto_restart(self) -> None:
        if not self._stuck_auto_pending_restart or self.is_running:
            return
        task_name = self._stuck_auto_task_name
        label = self._stuck_auto_task_label
        dry_run = self._stuck_auto_task_dry_run
        self._stuck_auto_pending_restart = False
        for b in self.benches.values():
            b.status = "unknown"
            b.remaining_sec = 0
            b.finish_ts = 0.0
            b.note = ""
        self.benches_updated.emit()
        try:
            self.start_maa_task(task_name, label, dry_run=dry_run, auto_recover=True)
        except Exception as exc:
            self.log_received.emit(f"[GUI] ⚠️ 自动重开启动失败: {exc}")
            self.notify_instance_action(
                f"⚠️ 卡顿自动重开失败（第 {self._stuck_auto_attempts}/{STUCK_AUTO_RESTART_MAX} 次）："
                f"重新启动任务失败（{exc}），已保持关闭游戏"
            )
            return
        if not self.is_running:
            self.log_received.emit("[GUI] ⚠️ 自动重开启动失败：任务进程未运行")
            self.notify_instance_action(
                f"⚠️ 卡顿自动重开失败（第 {self._stuck_auto_attempts}/{STUCK_AUTO_RESTART_MAX} 次）："
                "重新启动任务未成功，已保持关闭游戏"
            )
            return
        minutes = STUCK_IDLE_LIMIT_SEC // 60
        self.log_received.emit(
            f"[GUI] 第 {self._stuck_auto_attempts}/{STUCK_AUTO_RESTART_MAX} 次自动重开已启动，"
            f"启动 {minutes} 分钟后监控将检查 4 个制造台是否全部恢复制造倒计时"
        )
        self.notify_instance_action(
            f"🔄 卡顿自动重开：第 {self._stuck_auto_attempts}/{STUCK_AUTO_RESTART_MAX} 次已关闭游戏并重新启动任务，"
            f"启动 {minutes} 分钟后检查 4 个制造台是否全部恢复制造倒计时"
        )

    def _give_up_stuck_recovery(self) -> None:
        self._stuck_auto_pending_restart = False
        self._stuck_armed = False
        self._stuck_suspended = True
        self._stuck_give_up_in_progress = self.is_running
        self._stop_task_for_stuck_recovery()
        self._stuck_suspended = True
        max_n = STUCK_AUTO_RESTART_MAX
        msg = f"已自动重开 {max_n} 次仍未恢复，已关闭云游戏并停止任务，请人工处理"
        self.log_received.emit(f"[GUI] ⚠️ 卡顿自动恢复失败: {msg}")
        self.toast_requested.emit("warning", "卡顿自动恢复失败", msg)
        self.notify_instance_action(f"⚠️ 卡顿自动恢复失败：{msg}")

    def capture_stuck_screenshot(
        self, tag: str = "stuck", on_done: Callable[[bool], None] | None = None
    ) -> None:
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        port = int(self.gui_settings.get("cdp_port", 9229))
        worker = CaptureWorker(env, ctrl, port, parent=self, tag=tag)
        self._track_worker(worker)

        def finish(ok: bool) -> None:
            if on_done is not None:
                on_done(ok)

        def on_ok(path: str) -> None:
            self.log_received.emit(f"[GUI] 已保存卡顿现场截图: {path}")
            finish(True)

        def on_err(err: str) -> None:
            self.log_received.emit(f"[GUI] ⚠️ 卡顿现场截图失败: {err}")
            finish(False)

        worker.captured.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def _on_second_tick(self) -> None:
        now = time.time()
        changed = False
        completed_now = False
        for b in self.benches.values():
            if b.status == "crafting" and b.finish_ts > 0:
                rem = max(0, int(round(b.finish_ts - now)))
                if rem != b.remaining_sec:
                    b.remaining_sec = rem
                    changed = True
                if rem == 0:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.note = "预计已完工，待领取"
                    changed = True
                    completed_now = True
        if completed_now:
            self._save_bench_state()
        if changed:
            self.benches_updated.emit()
        self._poll_files(force=False)
        self._update_stuck_watchdog(time.time())

    def _latest_capture_path(self) -> Path:
        prod_p = PROJECT_ROOT / "captures" / "latest.png"
        if self.is_release_mode:
            return prod_p
        env = str(self.gui_settings.get("env", "prod"))
        dev_p = PROJECT_ROOT / "captures" / "dev" / "latest.png"
        if env == "dev" and dev_p.is_file():
            return dev_p
        if prod_p.is_file():
            return prod_p
        return dev_p if dev_p.is_file() else prod_p

    def _poll_files(self, *, force: bool) -> None:
        # 1. 最新截图
        cap = self._latest_capture_path()
        if cap.is_file():
            mtime = cap.stat().st_mtime
            if force or mtime != self._last_capture_mtime:
                self._last_capture_mtime = mtime
                self.screenshot_updated.emit(str(cap))

        # 2. 外部更新的制造台倒计时持久化文件
        if BENCH_STATE_PATH.is_file():
            mtime = BENCH_STATE_PATH.stat().st_mtime
            if not force and mtime != self._last_bench_mtime:
                self._load_bench_state()
                self.benches_updated.emit()

        # 3. 满仓告警文件
        if STASH_ALERT_PATH.is_file():
            mtime = STASH_ALERT_PATH.stat().st_mtime
            if force or mtime != self._last_alert_mtime:
                self._last_alert_mtime = mtime
                self.stash_alert = self._load_stash_alert()
                blocked = self.stash_alert.get("blocked_departments") or {}
                for dep in blocked:
                    if dep in self.benches:
                        self.benches[dep].status = "stash_full"
                        self.benches[dep].note = str(blocked[dep].get("reason") or "仓库空间不足")
                self.stash_alert_updated.emit(self.stash_alert)
                self.benches_updated.emit()
        elif self._last_alert_mtime != 0.0 or (force and self.stash_alert):
            self._last_alert_mtime = 0.0
            self.stash_alert = {}
            self.stash_alert_updated.emit({})

    def _append_session_log_file(self, line: str) -> None:
        """将 GUI 原始运行日志持久化到 debug/gui_session.log（超 2 MB 自动截留最近 1 MB），避免重启后反馈无 GUI 日志。"""
        try:
            GUI_SESSION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if GUI_SESSION_LOG_PATH.is_file() and GUI_SESSION_LOG_PATH.stat().st_size > _GUI_SESSION_ROTATE_BYTES:
                raw = GUI_SESSION_LOG_PATH.read_bytes()[-_GUI_SESSION_KEEP_BYTES:]
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
                GUI_SESSION_LOG_PATH.write_bytes(raw)
            with GUI_SESSION_LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _flush_log_spam_summary(self) -> None:
        if self._log_spam_repeat_count > 0:
            ts = datetime.now().strftime("%H:%M:%S")
            note = f"[{ts}] ... [上述底层错误连续刷屏重复 {self._log_spam_repeat_count} 次，已自动折叠] ..."
            self._raw_log_history.append(note)
            self._append_session_log_file(note)
            self._log_spam_repeat_count = 0

    def _on_raw_log_received(self, raw_line: str) -> None:
        entry = format_log_entry(raw_line)
        formatted = f"[{entry.timestamp}] {entry.raw_text}"

        # 对高频底层截屏报错等刷屏行做折叠，避免几千条重复错误把前序有效业务日志顶出缓存
        spam_sig = ""
        if any(k in entry.raw_text for k in ("PrintWindowScreencap", "Win32ControlUnitMgr::screencap", "handle_screencap")):
            spam_sig = _RE_LOG_SPAM_SIG.sub("", entry.raw_text).strip()

        if spam_sig and spam_sig == self._last_log_spam_sig:
            self._log_spam_repeat_count += 1
        else:
            self._flush_log_spam_summary()
            self._last_log_spam_sig = spam_sig
            self._raw_log_history.append(formatted)
            self._append_session_log_file(formatted)
            if len(self._raw_log_history) > 8000:
                self._raw_log_history = self._raw_log_history[-6000:]

        self.log_entry_received.emit(entry)

    def get_raw_log_history(self) -> list[str]:
        self._flush_log_spam_summary()
        return list(self._raw_log_history)

    def check_for_updates(self, *, manual: bool = False) -> None:
        """异步检查 GitHub 最新版本。"""
        if self._update_checking:
            if manual:
                self.toast_requested.emit("info", "检查更新", "正在检查最新版本，请稍候...")
            return
        self._update_checking = True
        worker = UpdateCheckWorker(
            manual=manual,
            mirror_mode=str(self.gui_settings.get("update_mirror_mode", "auto")),
            custom_mirror=str(self.gui_settings.get("update_mirror_url", "")),
            parent=self,
        )

        def _on_ok(info: UpdateInfo, is_manual: bool) -> None:
            self._update_checking = False
            self.latest_update_info = info
            self.update_check_finished.emit(info, is_manual)

        def _on_err(err: str, is_manual: bool) -> None:
            self._update_checking = False
            self.update_check_failed.emit(err, is_manual)

        worker.found_info.connect(_on_ok)
        worker.failed.connect(_on_err)
        self._track_worker(worker)
        worker.start()

    def _track_worker(self, worker: QThread) -> None:
        self._workers.append(worker)
        worker.finished.connect(lambda: self._workers.remove(worker) if worker in self._workers else None)
