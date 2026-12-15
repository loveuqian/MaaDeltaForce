from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QColor
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    FluentIcon,
    InfoBar,
    InfoBarPosition,
    MSFluentWindow,
    MessageBoxBase,
    NavigationItemPosition,
    PushButton,
    RadioButton,
    SubtitleLabel,
    Theme,
    setTheme,
    setThemeColor,
)

from agent.updater import UpdateInfo, launch_installer_update, launch_portable_update_script
from gui.coach_marks import CoachMarkStep, CoachMarksOverlay
from gui.feedback_dialog import FeedbackDialog
from gui.pages.dashboard import DashboardPage
from gui.pages.logs import LogPage
from gui.pages.profit import ProfitPage
from gui.pages.queue import QueuePage
from gui.pages.settings import SettingsPage
from gui.state import AppState
from gui.theme import ACCENT_COLOR, build_app_icon
from gui.update_dialog import UpdateDialog
from launch_cloud_shell import instance_name


class CloseConfirmDialog(MessageBoxBase):
    """首次点击右上角关闭按钮时的 Fluent 模态确认弹窗。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.title_lbl = SubtitleLabel("关闭窗口", self)
        self.desc_lbl = BodyLabel(
            "请选择点击关闭按钮时的行为（后续可随时在「系统设置 → 外观与系统托盘」中调整）：",
            self,
        )
        self.desc_lbl.setWordWrap(True)

        self.rb_tray = RadioButton("驻留后台托盘（推荐，挂机不中断）", self)
        self.rb_exit = RadioButton("直接关闭并退出应用", self)
        self.rb_tray.setChecked(True)

        self.chk_remember = CheckBox("记住我的选择，下次不再询问", self)
        self.chk_remember.setChecked(True)

        self.viewLayout.setSpacing(12)
        self.viewLayout.addWidget(self.title_lbl)
        self.viewLayout.addWidget(self.desc_lbl)
        self.viewLayout.addSpacing(4)
        self.viewLayout.addWidget(self.rb_tray)
        self.viewLayout.addWidget(self.rb_exit)
        self.viewLayout.addSpacing(4)
        self.viewLayout.addWidget(self.chk_remember)

        self.yesButton.setText("确定")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(430)

    def selected_action(self) -> str:
        return "tray" if self.rb_tray.isChecked() else "exit"

    def should_remember(self) -> bool:
        return self.chk_remember.isChecked()


class MainWindow(MSFluentWindow):
    """DeltaForceMaa Windows 11 Fluent 主窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.state = AppState(self)
        self._force_quit = False

        # 使用稳定的自定义 Fluent 深/浅背景色，避免 Win10/Win11 浅色系统下 Mica 透白导致深色白字不可见
        self.setMicaEffectEnabled(False)
        self.setCustomBackgroundColor(QColor("#F3F6FA"), QColor("#14181E"))

        self._apply_theme(str(self.state.gui_settings.get("theme", "dark")))
        setThemeColor(str(self.state.gui_settings.get("accent_color", ACCENT_COLOR)))

        self.setWindowTitle(f"DeltaForceMaa · 特勤处自动化控制台 [{instance_name()}]")
        self.app_icon = build_app_icon(64)
        self.setWindowIcon(self.app_icon)
        self.resize(1220, 820)
        self.setMinimumSize(1020, 700)

        # Sub-pages
        self.dashboard_page = DashboardPage(self.state, self)
        self.profit_page = ProfitPage(self.state, self)
        self.queue_page = QueuePage(self.state, self)
        self.log_page = LogPage(self.state, self)
        self.settings_page = SettingsPage(self.state, self)

        self._init_navigation()
        self._init_tray()
        self._connect_signals()
        self._center_on_screen()
        self._coach_overlay: CoachMarksOverlay | None = None

        # 首次使用时自动展示新手教学 Coach Marks
        if not bool(self.state.gui_settings.get("onboarding_completed", False)):
            QTimer.singleShot(450, self.start_onboarding)

        # 启动后延迟 3.5 秒静默检查更新（不阻塞冷启动）
        if bool(self.state.gui_settings.get("auto_check_update", True)):
            QTimer.singleShot(3500, lambda: self.state.check_for_updates(manual=False))

    def _init_navigation(self) -> None:
        self.addSubInterface(self.dashboard_page, FluentIcon.HOME, "总览")
        self.addSubInterface(self.profit_page, FluentIcon.MARKET, "收益榜")
        self.addSubInterface(self.queue_page, FluentIcon.EDIT, "队列")
        self.addSubInterface(self.log_page, FluentIcon.COMMAND_PROMPT, "日志")
        self.navigationInterface.addItem(
            routeKey="feedbackAction",
            icon=getattr(FluentIcon, "FEEDBACK", FluentIcon.CHAT),
            text="反馈",
            onClick=self._open_feedback_dialog,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
        )
        self.addSubInterface(
            self.settings_page,
            FluentIcon.SETTING,
            "设置",
            position=NavigationItemPosition.BOTTOM,
        )
        self.switchTo(self.dashboard_page)

    def _init_tray(self) -> None:
        self.tray_icon = QSystemTrayIcon(self.app_icon, self)
        self.tray_icon.setToolTip(f"DeltaForceMaa · 特勤处自动化控制台 [{instance_name()}]")

        menu = QMenu(self)
        act_show = QAction("显示主界面", self)
        act_show.triggered.connect(self._restore_from_tray)
        act_stop = QAction("停止当前任务", self)
        act_stop.triggered.connect(self.state.stop_maa_task)
        act_quit = QAction("彻底退出", self)
        act_quit.triggered.connect(self._quit_app)

        menu.addAction(act_show)
        menu.addAction(act_stop)
        menu.addSeparator()
        menu.addAction(act_quit)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _connect_signals(self) -> None:
        self.state.toast_requested.connect(self._show_toast)
        self.state.update_check_finished.connect(self._on_update_check_finished)
        self.state.update_check_failed.connect(self._on_update_check_failed)
        self.dashboard_page.jump_to_logs.connect(lambda: self.switchTo(self.log_page))
        self.log_page.feedback_requested.connect(self._open_feedback_dialog)
        self.settings_page.theme_changed.connect(self._on_theme_changed)
        self.settings_page.replay_onboarding_requested.connect(self.start_onboarding)

    def _open_feedback_dialog(self) -> None:
        dlg = FeedbackDialog(self.state, self)
        dlg.exec()

    def _build_onboarding_steps(self) -> list[CoachMarkStep]:
        dp = self.dashboard_page
        go_dash = lambda: self.switchTo(dp)

        def _nav_feedback_widget():
            try:
                return self.navigationInterface.widget("feedbackAction")
            except Exception:
                return None

        return [
            CoachMarkStep(
                title="第一步：启动后台云游戏并登录",
                description=(
                    "首次使用请先点击「启动云游戏外壳」，在弹出的 720p 窗口中登录你的 START 云游戏账号。"
                    "登录态会自动保存，之后启动挂机时也会自动拉起窗口，全程不占用键鼠。"
                ),
                target_getter=lambda: dp.btn_shell,
                before_show=go_dash,
                padding=8,
                radius=8,
            ),
            CoachMarkStep(
                title="第二步：选择制造规划策略",
                description=(
                    "默认「静态队列」会按左侧「队列」页保存的 user_config.yaml 部门队列顺序制造；"
                    "若想自动同步全网实时行情、为每个工作台选择每小时净利最高的物品，可切换为「联机最高时薪」。"
                ),
                target_getter=lambda: dp.combo_mode,
                before_show=go_dash,
                padding=8,
                radius=8,
            ),
            CoachMarkStep(
                title="第三步：一键启动无人值守挂机",
                description=(
                    "登录完成后点击这里，软件将自动进入特勤处、领取成品并开始新一轮制造。"
                    "当下次完工等待 ≥ 10 分钟时还会自动退出云游戏节省时长，完工前再自动重连收菜。"
                ),
                target_getter=lambda: dp.btn_loop,
                before_show=go_dash,
                padding=8,
                radius=8,
            ),
            CoachMarkStep(
                title="第四步：实时掌握 4 个工作台进度",
                description=(
                    "技术中心、工作台、制药台与防具台的制造状态和剩余时间一目了然。"
                    "倒计时按完工时间戳持久化保存，关闭软件再打开依然准确计时；若遇满仓会自动安全跳过并提醒。"
                ),
                target_getter=lambda: dp.bench_row_widget,
                before_show=go_dash,
                padding=8,
                radius=12,
            ),
            CoachMarkStep(
                title="第五步：后台实时画面预览",
                description=(
                    "不用切出云游戏窗口，勾选「自动刷新」并选择刷新频率（最高支持每 1/3 秒实时预览），"
                    "即可在控制台直接观察后台游戏画面；最小化到托盘时会自动暂停抓图省资源。"
                ),
                target_getter=lambda: dp.preview_card,
                before_show=go_dash,
                padding=6,
                radius=12,
            ),
            CoachMarkStep(
                title="第六步：一键脱敏反馈与更多设置",
                description=(
                    "使用中遇到识别异常，点左下角「反馈」即可一键提交自动脱敏后的诊断日志；"
                    "下方「设置」可调整满仓通知、自动更新与关闭行为，也可随时重看本新手引导。"
                ),
                target_getter=_nav_feedback_widget,
                before_show=go_dash,
                padding=8,
                radius=10,
            ),
        ]

    def start_onboarding(self) -> None:
        if self._coach_overlay is not None:
            try:
                self._coach_overlay.close()
            except Exception:
                pass
            self._coach_overlay = None
        self.switchTo(self.dashboard_page)
        overlay = CoachMarksOverlay(self, self._build_onboarding_steps())
        overlay.finished.connect(self._on_onboarding_finished)
        self._coach_overlay = overlay
        overlay.start()

    def _on_onboarding_finished(self, completed: bool) -> None:
        self._coach_overlay = None
        self.state.save_gui_settings({"onboarding_completed": True})
        if completed:
            self._show_toast("success", "新手引导完成", "祝你特勤处日进斗金！后续可随时在「设置 → 新手引导」重看。")

    def _on_update_check_finished(self, info: UpdateInfo, manual: bool) -> None:
        if not info.is_update_available:
            if manual:
                self._show_toast("success", "已是最新版本", f"当前版本 v{info.current_version} 已经是最新版本。")
            return

        if manual:
            self._open_update_dialog(info)
            return

        # 静默检查发现新版本：在右上角弹出可交互 InfoBar，不强行打断当前操作
        bar = InfoBar.info(
            title=f"发现新版本 {info.tag_name}",
            content=f"当前 v{info.current_version}，可点击查看更新内容并一键升级",
            orient=Qt.Orientation.Horizontal,
            isClosable=True,
            position=InfoBarPosition.TOP_RIGHT,
            duration=12000,
            parent=self,
        )
        btn = PushButton("查看更新", bar)
        btn.clicked.connect(lambda: (bar.close(), self._open_update_dialog(info)))
        bar.addWidget(btn)
        bar.show()

    def _on_update_check_failed(self, err: str, manual: bool) -> None:
        if manual:
            self._show_toast("warning", "检查更新失败", f"无法连接 GitHub Releases：{err}")

    def _open_update_dialog(self, info: UpdateInfo) -> None:
        gs = self.state.gui_settings
        dlg = UpdateDialog(
            info,
            mirror_mode=str(gs.get("update_mirror_mode", "auto")),
            custom_mirror=str(gs.get("update_mirror_url", "")),
            parent=self,
        )
        dlg.apply_requested.connect(self._apply_update_and_quit)
        dlg.exec()

    def _apply_update_and_quit(self, apply_mode: str, payload_path: str) -> None:
        try:
            self._force_quit = True
            if self.state.is_running:
                self.state.stop_maa_task()
            self.tray_icon.hide()
            path = Path(payload_path)
            if apply_mode == "installer":
                launch_installer_update(path)
            else:
                launch_portable_update_script(path)
            QApplication.quit()
        except Exception as exc:
            self._force_quit = False
            self.tray_icon.show()
            self._show_toast("error", "应用更新失败", str(exc))

    def _apply_theme(self, mode: str) -> None:
        if mode == "light":
            setTheme(Theme.LIGHT)
        elif mode == "auto":
            setTheme(Theme.AUTO)
        else:
            setTheme(Theme.DARK)

    def _on_theme_changed(self, mode: str) -> None:
        self._apply_theme(mode)
        self.dashboard_page.refresh_theme()
        self.profit_page.refresh_theme()
        self.queue_page.refresh_theme()
        self.log_page.refresh_theme()
        self.settings_page.refresh_theme()

    def _show_toast(self, level: str, title: str, content: str) -> None:
        fn_map = {
            "success": InfoBar.success,
            "warning": InfoBar.warning,
            "error": InfoBar.error,
            "info": InfoBar.info,
        }
        fn = fn_map.get(level, InfoBar.info)
        fn(
            title=title,
            content=content,
            orient=Qt.Orientation.Horizontal,
            isClosable=True,
            position=InfoBarPosition.TOP_RIGHT,
            duration=4000 if level in ("warning", "error") else 2800,
            parent=self,
        )

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        w = min(self.width(), max(980, geo.width() - 40))
        h = min(self.height(), max(680, geo.height() - 40))
        self.resize(w, h)
        x = geo.x() + (geo.width() - w) // 2
        y = geo.y() + (geo.height() - h) // 2
        self.move(max(geo.x(), x), max(geo.y(), y))

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.activateWindow()
        self.raise_()
        self.state.set_window_visible(True)

    def _minimize_to_tray(self) -> None:
        self.state.set_window_visible(False)
        self.hide()
        self.tray_icon.showMessage(
            "MaaDeltaForce 已最小化到托盘",
            "后台任务将继续运行，点击托盘图标可随时恢复窗口。",
            self.app_icon,
            2500,
        )

    def _quit_app(self) -> None:
        self._force_quit = True
        if self.state.is_running:
            self.state.stop_maa_task()
        self.tray_icon.hide()
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._force_quit:
            if self.state.is_running:
                self.state.stop_maa_task()
            self.tray_icon.hide()
            super().closeEvent(event)
            return

        action = str(self.state.gui_settings.get("close_action", "ask"))
        if action == "ask":
            event.ignore()
            dlg = CloseConfirmDialog(self)
            if dlg.exec():
                chosen = dlg.selected_action()
                if dlg.should_remember():
                    self.state.save_gui_settings({"close_action": chosen})
                if chosen == "tray":
                    self._minimize_to_tray()
                else:
                    self._quit_app()
            return

        if action == "tray":
            event.ignore()
            self._minimize_to_tray()
            return

        if self.state.is_running:
            self.state.stop_maa_task()
        self.tray_icon.hide()
        super().closeEvent(event)
