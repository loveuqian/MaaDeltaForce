from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    CheckBox,
    FluentIcon,
    PushButton,
    SearchLineEdit,
    TextEdit,
    TitleLabel,
)

from agent.craft_service import PROJECT_ROOT
from gui.log_formatter import LogEntry, render_log_html
from gui.state import AppState
from gui.theme import surface_palette


class LogPage(QWidget):
    """运行日志页面（面向普通用户的清晰动态 + 可选切换详细调试日志 + 全量时间戳）。"""

    feedback_requested = Signal()

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("logPage")
        self._entries: list[LogEntry] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 22, 28, 24)
        layout.setSpacing(14)

        # Top Bar
        top = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(TitleLabel("运行记录", self))
        self.sub_lbl = CaptionLabel("按时间记录收菜、补齐、制造与云游戏状态；排查问题时可勾选右侧「显示详细日志」", self)
        title_col.addWidget(self.sub_lbl)
        top.addLayout(title_col, 1)

        self.btn_feedback = PushButton(getattr(FluentIcon, "FEEDBACK", FluentIcon.CHAT), "反馈问题", self)
        self.btn_open_dir = PushButton(FluentIcon.FOLDER, "打开日志目录", self)
        self.btn_export = PushButton(FluentIcon.SAVE, "导出日志", self)
        self.btn_clear = PushButton(FluentIcon.DELETE, "清空", self)
        top.addWidget(self.btn_feedback)
        top.addWidget(self.btn_open_dir)
        top.addWidget(self.btn_export)
        top.addWidget(self.btn_clear)
        layout.addLayout(top)

        # Filter bar
        bar = QHBoxLayout()
        bar.setSpacing(12)
        self.search_edit = SearchLineEdit(self)
        self.search_edit.setPlaceholderText("按关键词过滤（如 满仓 / 工作台 / 领取 / 制造）...")
        self.chk_verbose = CheckBox("显示详细日志", self)
        self.chk_verbose.setChecked(False)
        self.chk_verbose.setToolTip("默认只显示简洁易懂的运行进度；勾选后显示底层原始调试输出")
        self.chk_autoscroll = CheckBox("自动滚动到底部", self)
        self.chk_autoscroll.setChecked(True)
        bar.addWidget(self.search_edit, 1)
        bar.addWidget(self.chk_verbose)
        bar.addWidget(self.chk_autoscroll)
        layout.addLayout(bar)

        # Log Viewer Card
        term_card = CardWidget(self)
        tc_layout = QVBoxLayout(term_card)
        tc_layout.setContentsMargins(12, 12, 12, 12)

        self.viewer = TextEdit(term_card)
        self.viewer.setReadOnly(True)
        font = QFont()
        font.setFamilies(["Consolas", "Microsoft YaHei UI", "Segoe UI Emoji"])
        font.setPointSize(10)
        self.viewer.setFont(font)
        tc_layout.addWidget(self.viewer)
        layout.addWidget(term_card, 1)

        self._connect_signals()
        self.refresh_theme()

    def _connect_signals(self) -> None:
        self.state.log_entry_received.connect(self._on_entry)
        self.search_edit.textChanged.connect(self._rerender)
        self.chk_verbose.stateChanged.connect(self._rerender)
        self.btn_feedback.clicked.connect(self.feedback_requested.emit)
        self.btn_clear.clicked.connect(self._on_clear)
        self.btn_export.clicked.connect(self._on_export)
        self.btn_open_dir.clicked.connect(self._on_open_dir)

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.sub_lbl.setStyleSheet(f"color: {pal['muted']};")
        self.viewer.setStyleSheet(
            f"QTextEdit {{ background-color: {pal['log_bg']}; color: {pal['log_fg']}; "
            "border: none; border-radius: 6px; padding: 10px; line-height: 1.5; }}"
        )

    def _should_display(self, entry: LogEntry, kw: str, verbose: bool) -> bool:
        if not verbose and entry.user_text is None:
            return False
        text = entry.raw_text if verbose else (entry.user_text or "")
        return (not kw) or (kw in text.lower())

    def _on_entry(self, entry: LogEntry) -> None:
        self._entries.append(entry)
        if len(self._entries) > 2500:
            self._entries = self._entries[-1800:]
        kw = self.search_edit.text().strip().lower()
        verbose = self.chk_verbose.isChecked()
        if self._should_display(entry, kw, verbose):
            self.viewer.append(render_log_html(entry, use_raw=verbose))
            if self.chk_autoscroll.isChecked():
                bar = self.viewer.verticalScrollBar()
                bar.setValue(bar.maximum())

    def _rerender(self) -> None:
        kw = self.search_edit.text().strip().lower()
        verbose = self.chk_verbose.isChecked()
        self.viewer.clear()
        for entry in self._entries:
            if self._should_display(entry, kw, verbose):
                self.viewer.append(render_log_html(entry, use_raw=verbose))
        if self.chk_autoscroll.isChecked():
            bar = self.viewer.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _on_clear(self) -> None:
        self._entries.clear()
        self.viewer.clear()

    def _on_export(self) -> None:
        default_name = f"maadf_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path, _ = QFileDialog.getSaveFileName(self, "导出运行日志", str(PROJECT_ROOT / default_name), "Text Files (*.txt)")
        if not path:
            return
        # 导出始终为完整详细日志，不随界面「显示详细日志」勾选或关键词过滤变化
        lines = []
        for e in self._entries:
            lines.append(f"[{e.timestamp}] {e.raw_text}")
        Path(path).write_text("\n".join(lines), encoding="utf-8")
        self.state.toast_requested.emit("success", "导出成功", f"日志已保存到 {Path(path).name}")

    def _on_open_dir(self) -> None:
        env = str(self.state.gui_settings.get("env", "prod"))
        target = PROJECT_ROOT / "debug" / env
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))
