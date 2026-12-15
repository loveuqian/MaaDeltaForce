from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    ComboBox,
    EditableComboBox,
    FluentIcon,
    Pivot,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SpinBox,
    StrongBodyLabel,
    TableWidget,
    TitleLabel,
)

from agent.craft_service import DEPARTMENTS, DEPARTMENT_LABELS
from gui.state import AppState
from gui.theme import surface_palette


class QueuePage(ScrollArea):
    """user_config.yaml 静态制造队列可视化编辑器。"""

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("queuePage")
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        self.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(28, 22, 28, 28)
        layout.setSpacing(16)

        # Header
        top = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(TitleLabel("静态制造队列", container))
        self.sub_lbl = CaptionLabel(
            "编辑 user_config.yaml（当规划模式选择「静态队列」或断网回退时使用；数量填 -1 表示无限循环）",
            container,
        )
        title_col.addWidget(self.sub_lbl)
        top.addLayout(title_col, 1)

        self.btn_reload = PushButton(FluentIcon.SYNC, "重新加载", container)
        self.btn_save = PrimaryPushButton(FluentIcon.SAVE, "保存全部队列", container)
        self.btn_save.setToolTip("一次保存 4 个部门当前编辑的静态制造队列")
        top.addWidget(self.btn_reload)
        top.addWidget(self.btn_save)
        layout.addLayout(top)

        # Main Card
        card = CardWidget(container)
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(18, 14, 18, 18)
        c_layout.setSpacing(14)

        pivot_row = QHBoxLayout()
        self.pivot = Pivot(card)
        for dep in DEPARTMENTS:
            self.pivot.addItem(
                routeKey=dep,
                text=DEPARTMENT_LABELS[dep],
                onClick=lambda _checked=False, d=dep: self._select_dep(d),
            )
        self.current_dep = "tech"
        self.pivot.setCurrentItem("tech")
        pivot_row.addWidget(self.pivot)
        pivot_row.addStretch(1)
        c_layout.addLayout(pivot_row)

        # Add Row Controls
        add_row = QHBoxLayout()
        add_row.setSpacing(10)

        self.combo_cat = ComboBox(card)
        self.combo_cat.setFixedWidth(130)
        self.combo_item = EditableComboBox(card)
        self.combo_item.setPlaceholderText("搜索或选择物品...")
        self.spin_qty = SpinBox(card)
        self.spin_qty.setRange(-1, 999)
        self.spin_qty.setValue(-1)
        self.spin_qty.setFixedWidth(120)
        self.btn_add = PrimaryPushButton(FluentIcon.ADD, "加入队列", card)

        add_row.addWidget(CaptionLabel("分类", card))
        add_row.addWidget(self.combo_cat)
        add_row.addWidget(CaptionLabel("物品", card))
        add_row.addWidget(self.combo_item, 1)
        add_row.addWidget(CaptionLabel("数量(-1无限)", card))
        add_row.addWidget(self.spin_qty)
        add_row.addWidget(self.btn_add)
        c_layout.addLayout(add_row)

        # Queue Table
        self.table = TableWidget(card)
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["顺位", "物品名称", "剩余制造数量"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(TableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(TableWidget.SelectionMode.SingleSelection)
        self.table.setBorderVisible(True)
        self.table.setBorderRadius(8)
        self.table.setMinimumHeight(320)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        c_layout.addWidget(self.table)

        # Row reorder actions
        act_row = QHBoxLayout()
        self.btn_up = PushButton(FluentIcon.UP, "上移", card)
        self.btn_down = PushButton(FluentIcon.DOWN, "下移", card)
        self.btn_del = PushButton(FluentIcon.DELETE, "删除选中", card)
        act_row.addWidget(self.btn_up)
        act_row.addWidget(self.btn_down)
        act_row.addWidget(self.btn_del)
        act_row.addStretch(1)
        c_layout.addLayout(act_row)

        layout.addWidget(card)
        layout.addStretch(1)

        self._queues: dict[str, list[tuple[str, int]]] = {d: [] for d in DEPARTMENTS}
        self._connect_signals()
        self.refresh_theme()
        self._load_from_disk()
        self._select_dep("tech")

    def _connect_signals(self) -> None:
        self.combo_cat.currentIndexChanged.connect(self._populate_items_for_category)
        self.btn_add.clicked.connect(self._on_add_item)
        self.btn_up.clicked.connect(lambda: self._move_selected(-1))
        self.btn_down.clicked.connect(lambda: self._move_selected(1))
        self.btn_del.clicked.connect(self._on_delete_selected)
        self.btn_reload.clicked.connect(self._on_reload)
        self.btn_save.clicked.connect(self._on_save)

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.sub_lbl.setStyleSheet(f"color: {pal['muted']};")

    def _load_from_disk(self) -> None:
        ucfg = self.state.get_user_config()
        for dep in DEPARTMENTS:
            raw = ucfg.get(dep) or []
            parsed: list[tuple[str, int]] = []
            for row in raw:
                if isinstance(row, (list, tuple)) and len(row) >= 2:
                    parsed.append((str(row[0]), int(row[1])))
            self._queues[dep] = parsed

    def _on_reload(self) -> None:
        self._load_from_disk()
        self._render_table()
        self.state.toast_requested.emit("info", "已重新加载", "已从 user_config.yaml 重新读取队列")

    def _select_dep(self, dep: str) -> None:
        self.current_dep = dep
        catalog = self.state.static_cfg["departments"].get(dep) or {}
        cats = ["全部分类"] + list(catalog.keys())
        self.combo_cat.blockSignals(True)
        self.combo_cat.clear()
        self.combo_cat.addItems(cats)
        self.combo_cat.setCurrentIndex(0)
        self.combo_cat.blockSignals(False)
        self._populate_items_for_category()
        self._render_table()

    def _populate_items_for_category(self) -> None:
        catalog = self.state.static_cfg["departments"].get(self.current_dep) or {}
        cat_name = self.combo_cat.currentText()
        if cat_name == "全部分类" or cat_name not in catalog:
            items = [name for lst in catalog.values() for name in lst]
        else:
            items = list(catalog[cat_name])
        self.combo_item.clear()
        self.combo_item.addItems(items)

    def _render_table(self) -> None:
        entries = self._queues.get(self.current_dep) or []
        self.table.setRowCount(len(entries))
        for r, (name, qty) in enumerate(entries):
            c0 = QTableWidgetItem(f"#{r + 1}")
            c0.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            c1 = QTableWidgetItem(name)
            c2 = QTableWidgetItem("无限循环 (-1)" if qty < 0 else f"{qty} 次")
            c2.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(r, 0, c0)
            self.table.setItem(r, 1, c1)
            self.table.setItem(r, 2, c2)

    def _on_add_item(self) -> None:
        name = self.combo_item.currentText().strip()
        if not name:
            return
        catalog = self.state.static_cfg["departments"].get(self.current_dep) or {}
        all_valid = {item for lst in catalog.values() for item in lst}
        if name not in all_valid:
            self.state.toast_requested.emit(
                "warning",
                "物品不在目录中",
                f"「{name}」不在 {DEPARTMENT_LABELS[self.current_dep]} 的 config.yaml 目录下，请从下拉列表选择",
            )
            return
        qty = int(self.spin_qty.value())
        self._queues[self.current_dep].append((name, qty))
        self._render_table()

    def _move_selected(self, delta: int) -> None:
        row = self.table.currentRow()
        entries = self._queues[self.current_dep]
        if row < 0 or row >= len(entries):
            return
        target = row + delta
        if target < 0 or target >= len(entries):
            return
        entries[row], entries[target] = entries[target], entries[row]
        self._render_table()
        self.table.selectRow(target)

    def _on_delete_selected(self) -> None:
        row = self.table.currentRow()
        entries = self._queues[self.current_dep]
        if 0 <= row < len(entries):
            entries.pop(row)
            self._render_table()

    def _on_save(self) -> None:
        self.state.save_department_queues({dep: list(self._queues.get(dep) or []) for dep in DEPARTMENTS})
