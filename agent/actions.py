from __future__ import annotations

import json
import os
import re
import time
import traceback
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from maa.context import Context
from maa.custom_action import CustomAction
from rapidfuzz import fuzz

from agent.capture_store import save_bgr_capture
from launch_cloud_shell import build_webhook_payload

from agent.craft_service import (
    DEPARTMENTS,
    DEPARTMENT_LABELS,
    PROJECT_ROOT,
    best_match_item,
    consume_queue_item,
    get_720p_coords,
    load_static_config,
    load_user_config,
    normalize_ocr_text,
    parse_price,
    parse_remain_seconds,
    resolve_wait_list,
)
from agent.profit_service import (
    DEFAULT_EXCLUDE_NAMES,
    add_persisted_exclude,
    fetch_best_hourly_plan,
    load_cached_profit_plan,
    print_profit_plan,
    sync_plan_to_user_config,
)


class SecurityVerifyRequiredError(RuntimeError):
    """交易处购买触发账号安全验证（如 G.T.I. SECURITY 扫码解锁），需立即中止本轮避免加重风控。"""


class BlackSiteFetchProfitsAction(CustomAction):
    """
    MaaFramework CustomAction：联机从 moligod.com 拉取实时特勤处制造快照，
    筛选各制造台每小时利润最高的 Top-N 方案并保存到 config/profit_plan.json。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        params: dict[str, Any] = {}
        if argv.custom_action_param:
            try:
                loaded = json.loads(argv.custom_action_param)
                if isinstance(loaded, dict):
                    params = loaded
            except Exception:
                params = {}

        level = params.get("level", "all")
        top_n = int(params.get("top_n", 5))
        min_hourly_profit = float(params.get("min_hourly_profit", 0.0))
        exclude = params.get("exclude", list(DEFAULT_EXCLUDE_NAMES))
        sync_user_cfg = bool(params.get("sync_user_config", False))

        try:
            plan = fetch_best_hourly_plan(
                level=level,
                top_n=top_n,
                min_hourly_profit=min_hourly_profit,
                exclude=exclude,
            )
            print_profit_plan(plan)
            if sync_user_cfg:
                sync_plan_to_user_config(plan)
                print("[ProfitPlan] 已将各部门每小时利润第 1 名同步写入 user_config.yaml")
            return CustomAction.RunResult(success=True)
        except Exception as exc:
            print(f"[ProfitPlan] 联机获取收益方案失败: {exc}")
            cached = load_cached_profit_plan()
            if cached:
                print("[ProfitPlan] 将回退使用本地缓存的 config/profit_plan.json")
                print_profit_plan(cached)
                return CustomAction.RunResult(success=True)
            return CustomAction.RunResult(success=False)


class BlackSiteCraftOrchestrator(CustomAction):
    """
    特勤处自动制造编排器（MaaFramework CustomAction）：
    - 所有图像识别优先调用 MaaFramework 内置 PP-OCRv6（720p 统一坐标）
    - 所有点击/滚轮/按键均通过 Pipeline 原子节点执行，天然自适应任意 16:9 分辨率
    - 支持两种规划来源：
      1. 静态队列模式 (use_profit_plan=False)：读取 user_config.yaml 队列并在制造后扣减数量
      2. 联机最高每小时利润模式 (use_profit_plan=True)：自动拉取/读取 moligod 实时 Top-N 方案并支持缺料自动顺延
    """

    def __init__(self) -> None:
        super().__init__()
        self.static_cfg = load_static_config()
        self.coords = get_720p_coords(self.static_cfg)
        self.last_sleep_request: dict[str, Any] | None = None
        self._last_cycle_image: np.ndarray | None = None

    # ---------- MaaFramework 原子操作封装（全 720p 坐标） ----------

    def _grab_image(self, context: Context) -> np.ndarray:
        img = context.tasker.controller.post_screencap().wait().get()
        if img is None:
            raise RuntimeError("MaaFramework 截图失败（返回 None）")
        return img

    def _diag_capture(
        self, context: Context, tag: str, img: np.ndarray | None = None
    ) -> None:
        """诊断抓帧，失败只记日志不影响主流程。"""
        try:
            frame = img if img is not None else self._grab_image(context)
            path, _ = save_bgr_capture(
                frame, tag, os.environ.get("MAADF_ENV", "prod")
            )
            print(f"[MaaCraft] 诊断现场截图({tag}): {path}")
        except Exception as exc:
            print(f"[MaaCraft] ⚠️ 诊断现场截图({tag})失败: {exc}")

    def _click(self, context: Context, x: int, y: int, post_delay_ms: int = 250) -> None:
        result = context.run_action(
            "BlackSiteClickAt",
            pipeline_override={
                "BlackSiteClickAt": {
                    "target": [int(x), int(y)],
                    "post_delay": int(post_delay_ms),
                }
            },
        )
        if not result or not result.success:
            raise RuntimeError(f"点击失败: ({x}, {y})")

    def _hover(self, context: Context, x: int, y: int) -> None:
        context.run_action(
            "BlackSiteHoverAt",
            pipeline_override={
                "BlackSiteHoverAt": {
                    "begin": [int(x), int(y)],
                    "end": [int(x), int(y)],
                }
            },
        )

    def _scroll_down(self, context: Context) -> None:
        context.run_action(
            "BlackSiteScrollListDown",
            pipeline_override={
                "BlackSiteScrollListDown": {
                    "target": [220, 360],
                }
            },
        )

    def _press_esc(self, context: Context) -> None:
        context.run_action("BlackSitePressEsc")

    def _press_space(self, context: Context) -> None:
        context.run_action("BlackSitePressSpace")

    # ---------- 识别辅助 ----------

    def _is_on_craft_page(self, context: Context, image: np.ndarray) -> bool:
        reco = context.run_recognition("BlackSiteCraftPageReady", image)
        return bool(reco and reco.hit)

    def _scan_department_status(self, context: Context, image: np.ndarray, dep: str) -> tuple[int, str]:
        """
        返回 (state, raw_info):
        -2: 空闲中
        -1: 制造完成待领取
        >=0: 剩余制造秒数
        """
        dc = self.coords["dash_page"][dep]

        free_reco = context.run_recognition(
            "BlackSiteScanFreeStatus",
            image,
            pipeline_override={
                "BlackSiteScanFreeStatus": {
                    "roi": dc["free_roi"],
                }
            },
        )
        if free_reco and free_reco.hit:
            txt = getattr(free_reco.best_result, "text", "空闲中")
            return -2, f"free={txt!r}"

        timer_reco = context.run_recognition(
            "BlackSiteScanTimer",
            image,
            pipeline_override={
                "BlackSiteScanTimer": {
                    "roi": dc["timer_roi"],
                }
            },
        )
        if timer_reco and timer_reco.hit and timer_reco.best_result is not None:
            raw_txt = getattr(timer_reco.best_result, "text", "")
            secs = parse_remain_seconds(raw_txt)
            if secs is not None:
                return secs, f"timer={raw_txt!r}"

        return -1, "completed(no free/timer)"

    def _scan_all_departments(self, context: Context, image: np.ndarray) -> dict[str, tuple[int, str]]:
        return {dep: self._scan_department_status(context, image, dep) for dep in DEPARTMENTS}

    def _build_reference_list(self, dep: str, category: str | None, target: str) -> list[str]:
        dep_catalog = self.static_cfg["departments"].get(dep) or {}
        if category and category in dep_catalog:
            ref = list(dep_catalog[category])
        else:
            ref = [item for items in dep_catalog.values() for item in items]
        if target not in ref:
            ref.append(target)
        return ref

    def _read_action_button_and_hint(
        self, context: Context, image: np.ndarray
    ) -> tuple[str, tuple[int, int] | None, str]:
        btn_reco = context.run_recognition("BlackSiteReadActionButton", image)
        btn_text = ""
        btn_center: tuple[int, int] | None = None
        if btn_reco and btn_reco.best_result is not None:
            btn_text = normalize_ocr_text(getattr(btn_reco.best_result, "text", ""))
            box = getattr(btn_reco.best_result, "box", None)
            if box is not None:
                if isinstance(box, (list, tuple)):
                    btn_center = (int(box[0] + box[2] // 2), int(box[1] + box[3] // 2))
                else:
                    btn_center = (int(box.x + box.w // 2), int(box.y + box.h // 2))

        hint_reco = context.run_recognition("BlackSiteReadActionHint", image)
        hint_text = ""
        if hint_reco and hint_reco.all_results:
            hint_text = " ".join(
                normalize_ocr_text(getattr(r, "text", ""))
                for r in hint_reco.all_results
                if getattr(r, "text", "")
            ).strip()
        return btn_text, btn_center, hint_text

    def _is_locked_by_prerequisite(self, btn_text: str, hint_text: str) -> bool:
        if any(k in btn_text for k in ("前往", "查看", "解锁", "升级")):
            return True
        if any(k in hint_text for k in ("可生产", "未解锁", "达到", "需要")):
            return True
        return False

    def _execute_selected_item_craft(
        self,
        context: Context,
        dep: str,
        target: str,
        *,
        consume_config: bool,
    ) -> bool:
        """
        处理新版制造详情页右下角按钮状态：
        - 有制造门槛（前往查看 / 可生产提示）-> 自动持久化排除到 config/profit_exclude.json 并返回 False
        - 一键补齐 -> 打开一键补齐清单并点击总价按钮购买（支持最多 3 次重试）
        - 生产 / 开始生产 -> 直接点击开始制造
        """
        img = self._grab_image(context)
        btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
        click_xy = btn_center or (1120, 633)
        print(f"[MaaCraft] {target} 详情按钮={btn_text!r} | 提示={hint_text!r}")

        if self._is_locked_by_prerequisite(btn_text, hint_text):
            reason = hint_text or f"按钮显示: {btn_text}"
            print(f"[MaaCraft] ⚠️ 检测到制造门槛，自动标记排除 {target} ({reason})")
            add_persisted_exclude(target, dep=dep, reason=reason)
            return False

        # 若缺少材料，走新版“一键补齐”清单
        if "补齐" in btn_text:
            for retry in range(3):
                if context.tasker.stopping:
                    return False
                print(f"[MaaCraft] 点击一键补齐 (第 {retry + 1} 次) {click_xy}...")
                self._click(context, click_xy[0], click_xy[1], post_delay_ms=1500)
                modal_img = self._grab_image(context)
                modal_title = context.run_recognition("BlackSiteBuyModalTitle", modal_img)
                if not (modal_title and modal_title.hit):
                    print(
                        f"[MaaCraft] 未检测到一键补齐清单弹窗，复核按钮状态"
                        f"（第 {retry + 1} 次，按钮={btn_text!r}，提示={hint_text!r}）"
                    )
                else:
                    price_reco = context.run_recognition("BlackSiteScanPrice", modal_img)
                    price = None
                    price_xy = (640, 502)
                    if price_reco and price_reco.hit and price_reco.best_result is not None:
                        price = parse_price(getattr(price_reco.best_result, "text", ""))
                        pbox = getattr(price_reco.best_result, "box", None)
                        if pbox is not None:
                            if isinstance(pbox, (list, tuple)):
                                price_xy = (int(pbox[0] + pbox[2] // 2), int(pbox[1] + pbox[3] // 2))
                            else:
                                price_xy = (int(pbox.x + pbox.w // 2), int(pbox.y + pbox.h // 2))

                    if price is None or price <= 0:
                        print(f"[MaaCraft] 一键补齐价格异常/含不可购材料 (price={price})，按 Esc 放弃该物品")
                        self._press_esc(context)
                        return False

                    print(f"[MaaCraft] 一键补齐清单总价 {price:,}，点击购买 {price_xy}...")
                    self._click(context, price_xy[0], price_xy[1], post_delay_ms=2500)

                # 买完后复检详情页按钮状态
                img = self._grab_image(context)

                # 优先检测交易冻结 / G.T.I. SECURITY 扫码安全验证弹窗，命中后立即熔断避免继续撞风控
                sec_hint = self._check_security_verify(context, img)
                if sec_hint:
                    raise SecurityVerifyRequiredError(sec_hint)

                # 处理交易行价格波动导致的购买失败确认弹窗（点掉后继续下一轮补齐重试）
                dismissed_confirm = self._dismiss_popup_confirm(context, img)
                if dismissed_confirm:
                    print("[MaaCraft] 检测到价格波动/购买确认弹窗，已自动点击确认并重试一键补齐...")
                    time.sleep(0.6)
                    img = self._grab_image(context)
                    sec_hint = self._check_security_verify(context, img)
                    if sec_hint:
                        raise SecurityVerifyRequiredError(sec_hint)

                # 如果补齐弹窗依然开着（比如涨价/部分缺货），关闭后再复检按钮
                still_modal = context.run_recognition("BlackSiteBuyModalTitle", img)
                if still_modal and still_modal.hit:
                    print("[MaaCraft] 一键补齐弹窗未关闭（可能缺货/价格波动），按 Esc 关闭")
                    self._press_esc(context)
                    time.sleep(0.5)
                    img = self._grab_image(context)

                btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
                if dismissed_confirm and not btn_text:
                    # 刚关闭价格波动弹窗后按钮可能仍在淡入过渡，补抓一帧再判断
                    time.sleep(0.6)
                    img = self._grab_image(context)
                    btn_text, btn_center, hint_text = self._read_action_button_and_hint(context, img)
                click_xy = btn_center or (1120, 633)
                if "生产" in btn_text or "制造" in btn_text:
                    break
                if "补齐" not in btn_text:
                    break

        if "生产" in btn_text or "制造" in btn_text:
            print(f"[MaaCraft] 材料已齐，点击 {btn_text!r} ({click_xy}) 开始制造 {target}")
            # 点生产前的详情页留证，便于事后核对按钮与材料状态
            self._diag_capture(context, f"produce_before_{dep}", img)
            self._click(context, click_xy[0], click_xy[1], post_delay_ms=2500)
            # 点完立刻抓一帧，区分"点击未生效/二次确认弹窗/页面跳走"三种情况
            try:
                after_click_img = self._grab_image(context)
                self._diag_capture(context, f"produce_after_{dep}", after_click_img)
                after_on_page = self._is_on_craft_page(context, after_click_img)
                print(f"[MaaCraft] {target} 点生产后 2.5s：在制造页={after_on_page}")
            except Exception as exc:
                print(f"[MaaCraft] {target} 点生产后抓帧/复核失败: {exc}")
            # 回特勤处主界面复核该制造台确实已进入倒计时，确认开造成功后再扣减静态队列
            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                self._diag_capture(context, f"produce_nopage_{dep}")
                raise RuntimeError(f"{target} 点击生产后无法确认制造台状态")
            state, raw = self._scan_department_status(context, dash_img, dep)
            if state < 0:
                self._diag_capture(context, f"produce_fail_{dep}", dash_img)
                print(f"[MaaCraft] {target} 点击生产后未检测到制造倒计时 ({raw})，保留队列")
                return False
            self._last_confirmed_craft = (dep, state, raw, time.time())
            if consume_config:
                consume_queue_item(dep)
            return True

        print(f"[MaaCraft] {target} 当前按钮状态无法直接生产 ({btn_text!r})，跳过")
        self._diag_capture(context, f"nobtn_{dep}", img)
        return False

    _LIST_OVERLAY_NOISE_KEYWORDS = (
        "菜单栏",
        "shift+tab",
        "shift",
        "快速唤起",
        "已解锁",
        "未解锁",
    )

    @classmethod
    def _is_list_overlay_noise(cls, text: str, bx: int, by: int) -> bool:
        """过滤制造列表左侧图标角标与 START 云游戏顶部悬浮提示（如「菜单栏在这里 / Shift+Tab / 8ms」）。"""
        if bx < 115 or by < 130:
            return True
        cleaned = normalize_ocr_text(text)
        if len(cleaned) < 2:
            return True
        lower = cleaned.lower()
        if any(kw in lower for kw in cls._LIST_OVERLAY_NOISE_KEYWORDS):
            return True
        if re.fullmatch(r"\d+\s*ms", lower) or re.fullmatch(r"\d+", lower):
            return True
        return False

    def _craft_in_list(
        self,
        context: Context,
        dep: str,
        category: str | None,
        target: str,
        *,
        consume_config: bool,
    ) -> bool:
        reference = self._build_reference_list(dep, category, target)
        factor = float(self.static_cfg["OCR_factors"][dep])

        self._hover(context, 220, 360)
        last_page_signature = ""
        stagnant_count = 0
        first_seen_item = ""
        last_seen_item = ""

        for page_idx in range(55):
            if context.tasker.stopping:
                return False

            img = self._grab_image(context)
            if self._is_on_craft_page(context, img):
                print(f"[MaaCraft] ⚠️ 当前已位于特勤处主界面，未处于 {dep} 物品列表，跳过本轮搜索（不按 Esc）")
                return False

            reco = context.run_recognition("BlackSiteScanItemList", img)

            ocr_entries: list[tuple[int, str, tuple[int, int, int, int]]] = []
            if reco and reco.all_results:
                for res in reco.all_results:
                    text = normalize_ocr_text(getattr(res, "text", ""))
                    box = getattr(res, "box", None)
                    if text and box is not None:
                        if isinstance(box, (list, tuple)):
                            bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
                        else:
                            bx, by, bw, bh = int(box.x), int(box.y), int(box.w), int(box.h)
                        if self._is_list_overlay_noise(text, bx, by):
                            continue
                        ocr_entries.append((by, text, (bx, by, bw, bh)))
                ocr_entries.sort(key=lambda item: item[0])

            if not ocr_entries:
                print(f"[MaaCraft] {dep} 第 {page_idx + 1} 页未识别到列表文本，尝试下滚")
                self._hover(context, 220, 360)
                self._scroll_down(context)
                continue

            if not first_seen_item:
                first_seen_item = ocr_entries[0][1]
            last_seen_item = ocr_entries[-1][1]

            for _, text, (bx, by, bw, bh) in ocr_entries:
                matched, score = best_match_item(text, reference)
                if matched == target and score >= factor:
                    cx = bx + bw // 2
                    cy = by + bh // 2
                    print(
                        f"[MaaCraft] 命中目标 {dep}/{target} "
                        f"(OCR={text!r}, score={score:.1f}, box=({cx},{cy}))"
                    )
                    self._click(context, cx, cy, post_delay_ms=1200)
                    ok = self._execute_selected_item_craft(
                        context,
                        dep,
                        target,
                        consume_config=consume_config,
                    )
                    self._ensure_back_on_craft_page(context)
                    return ok

            # 使用整页全部有效物品名作为签名，并要求连续 2 次无变化（第 1 次重校准悬停补滚）才判触底，
            # 彻底避免云游戏悬浮提示干扰或偶发丢滚轮导致提前误判触底。
            page_sig = "|".join(t[1] for t in ocr_entries)
            if last_page_signature and fuzz.ratio(last_page_signature, page_sig) >= 92:
                stagnant_count += 1
                if stagnant_count >= 2:
                    print(
                        f"[MaaCraft] 未找到 {dep}/{target}（已到列表底部，"
                        f"共扫描 {page_idx + 1} 页，首项={first_seen_item!r}，末项={last_seen_item!r}）"
                    )
                    self._ensure_back_on_craft_page(context)
                    return False
                self._hover(context, 220, 360)
                self._scroll_down(context)
                continue

            stagnant_count = 0
            last_page_signature = page_sig
            self._scroll_down(context)

        print(
            f"[MaaCraft] {dep}/{target} 超过最大滚动页数（首项={first_seen_item!r}，末项={last_seen_item!r}），返回主页面"
        )
        self._ensure_back_on_craft_page(context)
        return False

    def _resolve_department_candidates(
        self,
        *,
        use_profit_plan: bool,
        refresh_profit: bool,
        profit_level: int | str,
        profit_top_n: int,
        profit_min_hourly: float,
        profit_exclude: list[str],
    ) -> tuple[dict[str, list[tuple[str | None, str, str]]], bool]:
        """
        返回 ({dep: [(category_or_None, target_name, meta_desc), ...]}, consume_user_config)。
        """
        if use_profit_plan:
            plan = None
            if refresh_profit:
                try:
                    plan = fetch_best_hourly_plan(
                        level=profit_level,
                        top_n=profit_top_n,
                        min_hourly_profit=profit_min_hourly,
                        exclude=profit_exclude,
                    )
                    print_profit_plan(plan)
                except Exception as exc:
                    print(f"[MaaCraft] 实时拉取收益失败，尝试读取本地缓存: {exc}")
            if plan is None:
                plan = load_cached_profit_plan()
                if plan is not None:
                    print("[MaaCraft] 使用本地缓存收益方案 config/profit_plan.json")
                    print_profit_plan(plan)

            if plan is not None:
                result: dict[str, list[tuple[str | None, str, str]]] = {dep: [] for dep in DEPARTMENTS}
                deps_plan = plan.get("departments") or {}
                for dep in DEPARTMENTS:
                    dep_catalog = self.static_cfg["departments"].get(dep) or {}
                    for cand in deps_plan.get(dep) or []:
                        name = str(cand["game_name"])
                        cat = next((c for c, items in dep_catalog.items() if name in items), None)
                        meta = f"+{round(cand['profit_per_hour']):,}/h"
                        result[dep].append((cat, name, meta))
                return result, False

            print("[MaaCraft] 无可用联机收益方案，回退到 user_config.yaml 队列")

        user_cfg = load_user_config()
        wait_list = resolve_wait_list(self.static_cfg, user_cfg)
        result = {dep: [] for dep in DEPARTMENTS}
        for dep, entry in wait_list.items():
            if entry is not None:
                result[dep].append((entry[0], entry[1], "user_config"))
        return result, True

    def _check_stash_full(self, context: Context, image: np.ndarray) -> str | None:
        reco = context.run_recognition("BlackSiteDetectStashFull", image)
        if reco and reco.hit and reco.best_result is not None:
            return normalize_ocr_text(getattr(reco.best_result, "text", "仓库空间不足"))
        return None

    def _check_security_verify(self, context: Context, image: np.ndarray) -> str | None:
        reco = context.run_recognition("BlackSiteDetectSecurityVerify", image)
        if reco and reco.hit and reco.best_result is not None:
            return normalize_ocr_text(getattr(reco.best_result, "text", "安全验证"))
        return None

    def _dismiss_popup_confirm(self, context: Context, image: np.ndarray) -> bool:
        """安全点击识别到的通用确认/确定弹窗，先排查安全验证，再显式传入识别 box 并校验点击结果。"""
        sec_hint = self._check_security_verify(context, image)
        if sec_hint:
            raise SecurityVerifyRequiredError(sec_hint)

        # 价格变动提醒的按钮是价格数字非文字，通用词表匹配不到且会误匹配红字，按标题识别后直接点确认
        price_change = context.run_recognition("BlackSitePriceChangeTitle", image)
        if price_change and price_change.hit:
            self._click(context, 640, 504, post_delay_ms=800)
            print("[MaaCraft] 检测到价格变动提醒，已按新价格确认购买")
            return True

        confirm = context.run_recognition("BlackSiteDismissPopupConfirm", image)
        if not (confirm and confirm.hit):
            return False
        box = getattr(confirm, "box", None)
        if box is None and confirm.best_result is not None:
            box = getattr(confirm.best_result, "box", None)
        if box is None:
            return False
        result = context.run_action("BlackSiteDismissPopupConfirm", box=box)
        if not result or not result.success:
            raise RuntimeError("提示弹窗确认按钮点击失败")
        return True

    def _notify_security_verify(self, reason: str, webhook_url: str = "") -> None:
        msg = (
            f"[账号安全验证告警] 交易处购买触发安全验证（{reason}），"
            "已立即中止本轮购买避免加重风控，请打开云游戏窗口扫码解锁后再继续。"
        )
        print(f"[MaaCraft] ⚠️ {msg}")

        try:
            import winsound

            winsound.Beep(1000, 300)
            time.sleep(0.1)
            winsound.Beep(750, 350)
        except Exception:
            pass

        if webhook_url:
            try:
                body = json.dumps(
                    build_webhook_payload("三角洲账号安全验证提醒", msg),
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                print("[MaaCraft] 已发送安全验证 Webhook 告警通知")
            except Exception as exc:
                print(f"[MaaCraft] 发送安全验证 Webhook 失败（忽略）: {exc}")

    def _is_outside_blacksite(self, context: Context, image: np.ndarray) -> bool:
        """检测是否已误退到大厅/ESC菜单/3D备战界面，避免继续盲按 Esc。"""
        for node in ("PopupDismissEscMenu", "BlackSiteClickTopTab", "ReadyRoomPressTab"):
            reco = context.run_recognition(node, image)
            if reco and reco.hit:
                return True
        return False

    def _ensure_back_on_craft_page(self, context: Context, *, allow_enter: bool = True) -> np.ndarray:
        """若当前停留在提示弹窗/子页面/甚至大厅与ESC菜单，安全恢复到特勤处制造主页面。"""
        for attempt in range(3):
            img = self._grab_image(context)
            on_page = self._is_on_craft_page(context, img)
            print(f"[MaaCraft] 恢复制造页 第 {attempt + 1}/3 次：on_craft_page={on_page}")
            if on_page:
                return img
            sec_hint = self._check_security_verify(context, img)
            if sec_hint:
                raise SecurityVerifyRequiredError(sec_hint)
            if allow_enter and self._is_outside_blacksite(context, img):
                print("[MaaCraft] 检测到已不在特勤处内（大厅/ESC菜单），调用 EnterBlackSiteEntry 自动返回...")
                _enter_t0 = time.time()
                context.run_task("EnterBlackSiteEntry")
                img = self._grab_image(context)
                _on_page = self._is_on_craft_page(context, img)
                print(f"[MaaCraft] EnterBlackSiteEntry 返回：耗时 {time.time() - _enter_t0:.1f}s，回到制造页={_on_page}")
                if _on_page:
                    return img
                continue
            if self._dismiss_popup_confirm(context, img):
                print(f"[MaaCraft] 恢复制造页 第 {attempt + 1}/3 次：点掉了确认弹窗")
                time.sleep(0.5)
                continue
            print(f"[MaaCraft] 恢复制造页 第 {attempt + 1}/3 次：未匹配弹窗，按 Esc")
            self._press_esc(context)
            time.sleep(0.6)

        img = self._grab_image(context)
        if allow_enter and not self._is_on_craft_page(context, img):
            print("[MaaCraft] 多次返回未见特勤处主界面，调用 EnterBlackSiteEntry 兜底恢复...")
            context.run_task("EnterBlackSiteEntry")
            img = self._grab_image(context)
        return img

    def _enter_department_list(self, context: Context, dep: str, click_pt: list[int]) -> bool:
        """确保从特勤处主界面点击进入目标制造台列表，防止后台无悬停点击或瞬时弹窗吞点击。"""
        label = DEPARTMENT_LABELS[dep]
        max_attempts = 3
        last_after_img: np.ndarray | None = None
        for attempt in range(max_attempts):
            if context.tasker.stopping:
                return False
            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                print(f"[MaaCraft] ⚠️ 无法回到特勤处主界面，放弃进入 {label}")
                return False
            # 先发送一次悬停移动指针到目标卡片，避免刚从上一部门按 Esc 返回后 PostMessage 直接点击被吞
            self._hover(context, click_pt[0], click_pt[1])
            self._click(context, click_pt[0], click_pt[1], post_delay_ms=2000)
            after_img = self._grab_image(context)
            last_after_img = after_img
            if not self._is_on_craft_page(context, after_img):
                return True
            # 若存在未遮挡左上角“技术中心”的局部确认弹窗，尝试先关闭再重试
            if self._dismiss_popup_confirm(context, after_img):
                print(f"[MaaCraft] 点击 {label} 后检测到局部弹窗，尝试关闭后重试...")
                time.sleep(0.5)
            if attempt + 1 < max_attempts:
                print(
                    f"[MaaCraft] 点击 {label} ({click_pt}) 后仍停留在主界面，"
                    f"重试第 {attempt + 2}/{max_attempts} 次..."
                )
                time.sleep(0.5)
        diag_info = ""
        if last_after_img is not None:
            try:
                _, raw_info = self._scan_department_status(context, last_after_img, dep)
                diag_info = f"（当前卡片识别={raw_info}）"
            except Exception:
                pass
        print(f"[MaaCraft] ⚠️ 多次点击仍未能进入 {label} 列表页{diag_info}")
        return False

    def _notify_stash_full(self, dep: str, reason: str, webhook_url: str = "") -> None:
        label = DEPARTMENT_LABELS[dep]
        msg = f"[特勤处满仓告警] {label}({dep}) 产物无法领取（{reason}），已跳过该部门，其余部门继续运行，请上线清理仓库。"
        print(f"[MaaCraft] ⚠️ {msg}")

        # 1. 本地蜂鸣提醒（非阻塞，失败忽略）
        try:
            import winsound

            winsound.Beep(900, 250)
            time.sleep(0.1)
            winsound.Beep(650, 350)
        except Exception:
            pass

        # 2. 落盘告警状态，便于外部监控/UI读取
        try:
            alert_path = PROJECT_ROOT / "config" / "stash_alert.json"
            existing: dict[str, Any] = {}
            if alert_path.is_file():
                try:
                    existing = json.loads(alert_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            blocked = existing.get("blocked_departments") if isinstance(existing.get("blocked_departments"), dict) else {}
            blocked[dep] = {
                "label": label,
                "reason": reason,
                "detected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            alert_path.parent.mkdir(parents=True, exist_ok=True)
            alert_path.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "message": msg,
                        "blocked_departments": blocked,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            print(f"[MaaCraft] 写入 stash_alert.json 失败（忽略）: {exc}")

        # 3. 可选 Webhook 推送（兼容飞书/钉钉/通用 JSON Webhook）
        if webhook_url:
            try:
                body = json.dumps(
                    build_webhook_payload("三角洲特勤处满仓提醒", msg),
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    webhook_url,
                    data=body,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                print("[MaaCraft] 已发送满仓 Webhook 通知")
            except Exception as exc:
                print(f"[MaaCraft] 发送满仓 Webhook 失败（忽略）: {exc}")

    def _clear_stash_alert_if_resolved(self, dep: str) -> None:
        alert_path = PROJECT_ROOT / "config" / "stash_alert.json"
        if not alert_path.is_file():
            return
        try:
            data = json.loads(alert_path.read_text(encoding="utf-8"))
            blocked = data.get("blocked_departments")
            if isinstance(blocked, dict) and dep in blocked:
                del blocked[dep]
                if not blocked:
                    alert_path.unlink(missing_ok=True)
                else:
                    data["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                    alert_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _claim_completed_department(
        self, context: Context, dep: str, click_pt: list[int], webhook_url: str = ""
    ) -> tuple[bool, str]:
        """
        安全领取已完成部门产物，带瞬时顶部 Toast 检测与主界面状态双保险复核：
        - 点击后 450ms 立即抓帧检测顶部瞬时 Toast「仓库空间不足」（该提示约 1s 内消失）
        - 若未出现满仓 Toast，则等待领取弹窗出现并按 Space 确认
        - 最后回到特勤处主界面复核该部门是否确实变为空闲中(-2)
        """
        label = DEPARTMENT_LABELS[dep]
        print(f"[MaaCraft] 收取 {label} 完成物品...")
        self._click(context, click_pt[0], click_pt[1], post_delay_ms=450)

        # 第 1 道防线：450ms 立即捕捉顶部瞬时“仓库空间不足” Toast
        img_fast = self._grab_image(context)
        full_hint = self._check_stash_full(context, img_fast)
        if full_hint:
            self._notify_stash_full(dep, full_hint, webhook_url=webhook_url)
            return False, full_hint

        # 若仍留在主页面再快速补查一帧（防止网络延迟导致 Toast 稍晚弹出）
        if self._is_on_craft_page(context, img_fast):
            time.sleep(0.45)
            img_mid = self._grab_image(context)
            full_hint = self._check_stash_full(context, img_mid)
            if full_hint:
                self._notify_stash_full(dep, full_hint, webhook_url=webhook_url)
                return False, full_hint
            img_after_click = img_mid
        else:
            time.sleep(1.2)
            img_after_click = self._grab_image(context)

        if not self._is_on_craft_page(context, img_after_click):
            self._press_space(context)
            time.sleep(1.5)
            img_after_space = self._grab_image(context)
            full_hint = self._check_stash_full(context, img_after_space)

        # 第 2 道防线：回到主界面复核部门状态是否真的变为“空闲中”
        dash_img = self._ensure_back_on_craft_page(context)
        if not full_hint:
            full_hint = self._check_stash_full(context, dash_img)

        new_state, raw_info = self._scan_department_status(context, dash_img, dep)
        if new_state == -2:
            self._clear_stash_alert_if_resolved(dep)
            print(f"[MaaCraft] {label} 领取成功（当前已变为空闲中）")
            return True, ""

        reason = full_hint or f"领取后仍未变为空闲（{raw_info}，疑似仓库空间不足）"
        self._notify_stash_full(dep, reason, webhook_url=webhook_url)
        return False, reason

    def _save_bench_state(
        self,
        status: dict[str, tuple[int, str]],
        stash_full_deps: set[str] | None = None,
        finish_ts_map: dict[str, float] | None = None,
    ) -> None:
        """将当前 4 个制造台状态与预计完工时间戳原子落盘到 config/bench_state.json，供 GUI 实时同步与重启后继续倒计时。"""
        blocked = stash_full_deps or set()
        ts_map = finish_ts_map or {}
        now = time.time()
        benches: dict[str, dict[str, Any]] = {}
        for dep in DEPARTMENTS:
            state, _ = status.get(dep, (-2, ""))
            if dep in blocked:
                benches[dep] = {"status": "stash_full", "finish_ts": 0.0, "note": "仓库空间不足，等待人工清仓"}
            elif state == -2:
                benches[dep] = {"status": "idle", "finish_ts": 0.0, "note": "当前空闲"}
            elif state == -1:
                benches[dep] = {"status": "completed", "finish_ts": 0.0, "note": "已完成，待领取"}
            else:
                ft = float(ts_map.get(dep) or 0.0)
                if ft <= 0.0:
                    ft = now + int(state)
                benches[dep] = {
                    "status": "crafting",
                    "finish_ts": round(ft, 3),
                    "note": "制造中",
                }
        try:
            path = PROJECT_ROOT / "config" / "bench_state.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "benches": benches,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp_path, path)
        except Exception:
            pass

    def _run_one_cycle(
        self, context: Context, params: dict[str, Any], cycle_idx: int
    ) -> tuple[list[int], set[str], set[str]]:
        dry_run = bool(params.get("dry_run", False))
        use_profit_plan = bool(params.get("use_profit_plan", False))
        refresh_profit = bool(params.get("refresh_profit", True)) if cycle_idx == 0 else True
        profit_level = params.get("profit_level", "all")
        profit_top_n = int(params.get("profit_top_n", 5))
        profit_min_hourly = float(params.get("profit_min_hourly", 0.0))
        profit_exclude = list(params.get("profit_exclude", list(DEFAULT_EXCLUDE_NAMES)))

        user_cfg = load_user_config()
        webhook_url = str(params.get("notify_webhook_url") or user_cfg.get("notify_webhook_url") or "").strip()

        candidates_map, consume_config = self._resolve_department_candidates(
            use_profit_plan=use_profit_plan,
            refresh_profit=refresh_profit,
            profit_level=profit_level,
            profit_top_n=profit_top_n,
            profit_min_hourly=profit_min_hourly,
            profit_exclude=profit_exclude,
        )

        img = self._grab_image(context)
        if not self._is_on_craft_page(context, img):
            sec_hint = self._check_security_verify(context, img)
            if sec_hint:
                self._notify_security_verify(sec_hint, webhook_url=webhook_url)
                raise SecurityVerifyRequiredError(sec_hint)
            if dry_run:
                raise RuntimeError("当前不在特勤处制造主页面（dry_run 模式不自动跳转）")
            print("[MaaCraft] 当前不在特勤处制造主页面，尝试自动进入...")
            _enter_t0 = time.time()
            context.run_task("EnterBlackSiteEntry")
            img = self._grab_image(context)
            _on_page = self._is_on_craft_page(context, img)
            print(f"[MaaCraft] EnterBlackSiteEntry 返回：耗时 {time.time() - _enter_t0:.1f}s，回到制造页={_on_page}")
            if not _on_page:
                raise RuntimeError("无法进入特勤处制造主页面，请检查游戏画面")

        status = self._scan_all_departments(context, img)
        scan_ts = time.time()
        live_status: dict[str, tuple[int, str]] = dict(status)
        live_finish_ts: dict[str, float] = {
            dep: (scan_ts + int(st) if st >= 0 else 0.0)
            for dep, (st, _) in status.items()
        }
        self._save_bench_state(live_status, finish_ts_map=live_finish_ts)
        mode_tag = "联机每小时最高利润" if (use_profit_plan and not consume_config) else "user_config队列"
        print(f"[MaaCraft] 当前特勤处状态（规划模式: {mode_tag}）：")
        for dep in DEPARTMENTS:
            state, raw = status[dep]
            label = DEPARTMENT_LABELS[dep]
            if state == -2:
                desc = "空闲中"
            elif state == -1:
                desc = "已完成(待领取)"
            else:
                desc = f"制造中 {state // 3600}:{(state % 3600) // 60:02d}:{state % 60:02d}"
            cands = candidates_map[dep]
            plan_desc = f"{cands[0][1]} ({cands[0][2]})" if cands else "None"
            if len(cands) > 1:
                plan_desc += f" [+{len(cands) - 1}备选]"
            print(f"  - {label}({dep:<7}): {desc:<18} | {raw} | 目标={plan_desc}")

        if dry_run:
            return [s for s, _ in status.values() if s >= 0], set(), set()

        stash_full_deps: set[str] = set()
        failed_deps: set[str] = set()
        navigation_failed_deps: set[str] = set()
        for dep in DEPARTMENTS:
            if context.tasker.stopping:
                break
            state, _ = status[dep]
            click_pt = self.coords["dash_page"][dep]["click_point"]

            if state not in (-1, -2):
                continue

            dash_img = self._ensure_back_on_craft_page(context)
            if not self._is_on_craft_page(context, dash_img):
                print(f"[MaaCraft] ⚠️ 无法回到特勤处主界面，中止 {DEPARTMENT_LABELS[dep]} 处理")
                break

            if state == -1:
                claimed_ok, _ = self._claim_completed_department(context, dep, click_pt, webhook_url=webhook_url)
                if claimed_ok:
                    state = -2
                    live_status[dep] = (-2, "claimed")
                    live_finish_ts[dep] = 0.0
                    self._save_bench_state(
                        live_status,
                        stash_full_deps=stash_full_deps,
                        finish_ts_map=live_finish_ts,
                    )
                else:
                    stash_full_deps.add(dep)
                    live_finish_ts[dep] = 0.0
                    self._save_bench_state(
                        live_status,
                        stash_full_deps=stash_full_deps,
                        finish_ts_map=live_finish_ts,
                    )
                    continue

            if state == -2 and candidates_map[dep]:
                crafted_ok = False
                for rank, (category, target, meta) in enumerate(candidates_map[dep], start=1):
                    if context.tasker.stopping:
                        break
                    print(
                        f"[MaaCraft] 进入 {DEPARTMENT_LABELS[dep]} 尝试第 {rank} 候选: "
                        f"{target} ({meta})"
                    )
                    if not self._enter_department_list(context, dep, click_pt):
                        navigation_failed_deps.add(dep)
                        break
                    self._last_confirmed_craft = None
                    try:
                        ok = self._craft_in_list(
                            context,
                            dep,
                            category,
                            target,
                            consume_config=consume_config,
                        )
                    except SecurityVerifyRequiredError as exc:
                        self._notify_security_verify(str(exc), webhook_url=webhook_url)
                        try:
                            self._press_esc(context)
                        except Exception:
                            pass
                        raise
                    if ok:
                        crafted_ok = True
                        confirmed = getattr(self, "_last_confirmed_craft", None)
                        if confirmed and confirmed[0] == dep and confirmed[1] >= 0:
                            c_state, c_raw, c_ts = confirmed[1], confirmed[2], confirmed[3]
                            live_status[dep] = (c_state, c_raw)
                            live_finish_ts[dep] = c_ts + int(c_state)
                            self._save_bench_state(
                                live_status,
                                stash_full_deps=stash_full_deps,
                                finish_ts_map=live_finish_ts,
                            )
                            print(
                                f"  - {DEPARTMENT_LABELS[dep]}({dep:<7}): "
                                f"剩余 {c_state // 3600}:{(c_state % 3600) // 60:02d}:{c_state % 60:02d}"
                                f"（已开工 {target}）"
                            )
                        break
                    print(f"[MaaCraft] 候选 #{rank} ({target}) 未成功，自动顺延下一候选...")
                if not crafted_ok:
                    failed_deps.add(dep)

        final_img = self._ensure_back_on_craft_page(context)
        if not self._is_on_craft_page(context, final_img):
            raise RuntimeError("本轮结束后无法返回特勤处主页面，停止读取制造台状态")
        final_status = self._scan_all_departments(context, final_img)
        self._save_bench_state(final_status, stash_full_deps=stash_full_deps)
        self._last_cycle_image = final_img
        remain_times: list[int] = []
        print("[MaaCraft] 本轮结束状态：")
        for dep in DEPARTMENTS:
            state, _ = final_status[dep]
            label = DEPARTMENT_LABELS[dep]
            if dep in stash_full_deps:
                print(f"  - {label}({dep:<7}): 已完成（仓库满跳过，等待人工清仓）")
                continue
            if state == -2:
                if dep in failed_deps:
                    print(f"  - {label}({dep:<7}): 空闲中（本轮候选均未成功，已跳过立即重试）")
                    if dep in navigation_failed_deps and getattr(self, "_consecutive_nav_retries", 0) < 2:
                        # 偶发导航点击漏进列表页时 60 秒内快速补试（最多连续 2 次，避免持续遮挡导致无限空转）
                        remain_times.append(30)
                else:
                    if candidates_map[dep]:
                        remain_times.append(0)
                    print(f"  - {label}({dep:<7}): 空闲中")
            elif state == -1:
                remain_times.append(0)
                print(f"  - {label}({dep:<7}): 已完成")
            else:
                failed_deps.discard(dep)
                self._clear_stash_alert_if_resolved(dep)
                remain_times.append(state)
                print(
                    f"  - {label}({dep:<7}): 剩余 "
                    f"{state // 3600}:{(state % 3600) // 60:02d}:{state % 60:02d}"
                )
        if navigation_failed_deps:
            self._consecutive_nav_retries = getattr(self, "_consecutive_nav_retries", 0) + 1
        else:
            self._consecutive_nav_retries = 0
        return remain_times, stash_full_deps, failed_deps

    def _sleep_with_keepalive(self, context: Context, total_sec: int, interval: int) -> None:
        wake_at = datetime.now() + timedelta(seconds=total_sec)
        print(
            f"[MaaCraft] 等待 {total_sec // 3600}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d} "
            f"（预计 {wake_at.strftime('%H:%M:%S')} 激活，保活间隔={interval}s）"
        )
        remaining = total_sec
        spot = self.coords["list_black_spot"]
        while remaining > 0 and not context.tasker.stopping:
            step = min(remaining, interval if interval > 0 else 5)
            for _ in range(step):
                if context.tasker.stopping:
                    return
                time.sleep(1)
            remaining -= step
            if remaining > 0 and interval > 0 and not context.tasker.stopping:
                try:
                    self._hover(context, spot[0], spot[1])
                except Exception as exc:
                    print(f"[MaaCraft] 保活悬停失败（忽略）: {exc}")

    def _is_cloud_exited(self, context: Context, image: np.ndarray) -> bool:
        for node in ("CloudExitAlreadyExited", "CloudExitSummaryModal"):
            reco = context.run_recognition(node, image)
            if reco and reco.hit:
                return True
        return False

    def _exit_cloud_game_for_wait(self, context: Context) -> bool:
        """在长时间等待前安全退出 START 云游戏（Shift+Tab → 退出游戏 → 确认），返回是否成功退回主页。"""
        try:
            img = self._grab_image(context)
            if self._is_cloud_exited(context, img):
                return True
            context.run_task("ExitCloudGameEntry")
            after_img = self._grab_image(context)
            return self._is_cloud_exited(context, after_img)
        except Exception as exc:
            print(f"[MaaCraft] ⚠️ 尝试退出云游戏时出现异常（将回退为在线保活等待）: {exc}")
            return False

    def _sleep_while_exited(self, context: Context, total_sec: int, lead_sec: int) -> None:
        wake_at = datetime.now() + timedelta(seconds=total_sec)
        print(
            f"[MaaCraft] 已退出云游戏省时长，休眠 "
            f"{total_sec // 3600}:{(total_sec % 3600) // 60:02d}:{total_sec % 60:02d} "
            f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动重启云游戏并收菜）"
        )
        for _ in range(total_sec):
            if context.tasker.stopping:
                return
            time.sleep(1)

    @staticmethod
    def _resolve_bool_setting(params: dict[str, Any], user_cfg: dict[str, Any], key: str, default: bool) -> bool:
        if key in params and params[key] is not None:
            return bool(params[key])
        if key in user_cfg and user_cfg[key] is not None:
            return bool(user_cfg[key])
        return default

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        try:
            return self._run(context, argv)
        except Exception as exc:
            # 防止未捕获异常逃逸到 MaaFramework ctypes 回调边界导致误报成功
            print(f"[MaaCraft] 任务失败: {exc}")
            traceback.print_exc()
            return CustomAction.RunResult(success=False)

    def _precheck_local_bench_skip_login(
        self, params: dict[str, Any], cycle_idx: int
    ) -> dict[str, Any] | None:
        """本地 4 台都在倒计时且离最近完工足够久时，跳过上游戏、直接休眠到点。"""
        path = PROJECT_ROOT / "config" / "bench_state.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        raw = data.get("benches") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return None
        now = time.time()
        finishes: list[float] = []
        for dep in DEPARTMENTS:
            item = raw.get(dep)
            if not isinstance(item, dict) or str(item.get("status") or "") != "crafting":
                return None
            ft = float(item.get("finish_ts") or 0.0)
            if ft <= now:
                return None
            finishes.append(ft)
        user_cfg = load_user_config()
        if not self._resolve_bool_setting(params, user_cfg, "auto_exit_cloud_on_wait", True):
            return None
        exit_min_wait = int(
            params.get("cloud_exit_min_wait")
            or user_cfg.get("cloud_exit_min_wait")
            or 600
        )
        wake_lead = int(
            params.get("cloud_wake_lead_seconds")
            or user_cfg.get("cloud_wake_lead_seconds")
            or 150
        )
        wait_sec = min(finishes) - now + 30
        if wait_sec < exit_min_wait:
            return None
        sleep_sec = max(30, int(wait_sec) - wake_lead)
        hh, rem = divmod(sleep_sec, 3600)
        mm, ss = divmod(rem, 60)
        print(
            f"[MaaCraft] 本地记录 4 台均在倒计时，距最近完工约 "
            f"{int(wait_sec) // 3600}:{(int(wait_sec) % 3600) // 60:02d}:{int(wait_sec) % 60:02d}，"
            f"跳过上游戏核对，直接休眠 {hh}:{mm:02d}:{ss:02d}（提前 {wake_lead}s 唤醒收菜）"
        )
        return {
            "action": "close_shell_and_sleep",
            "sleep_sec": sleep_sec,
            "wake_lead": wake_lead,
            "cycle_idx": cycle_idx,
        }

    def _run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        params: dict[str, Any] = {}
        if argv.custom_action_param:
            try:
                loaded = json.loads(argv.custom_action_param)
                if isinstance(loaded, dict):
                    params = loaded
            except Exception:
                params = {}

        dry_run = bool(params.get("dry_run", False))
        loop = bool(params.get("loop", False))
        keepalive_interval = int(params.get("keepalive_interval", 180))
        runner_handles_shell_sleep = bool(params.get("runner_handles_shell_sleep", False))

        self.last_sleep_request = None
        cycle_idx = int(params.get("cycle_idx", 0))

        # 仅在任务首次启动时用本地快照选择跳过上游戏；唤醒/重连后照常上游戏核对
        if (
            cycle_idx == 0
            and loop
            and not dry_run
            and runner_handles_shell_sleep
        ):
            skip_req = self._precheck_local_bench_skip_login(params, cycle_idx)
            if skip_req:
                self.last_sleep_request = skip_req
                return CustomAction.RunResult(success=True)

        while not context.tasker.stopping:
            try:
                remain_times, stash_full_deps, failed_deps = self._run_one_cycle(context, params, cycle_idx)
            except SecurityVerifyRequiredError as exc:
                # 账号触发交易安全验证/冻结时绝不继续重连撞墙，若开启了省时长退出则先退游释放时长再安全停止
                user_cfg = load_user_config()
                auto_exit_cloud = self._resolve_bool_setting(params, user_cfg, "auto_exit_cloud_on_wait", True)
                if loop and auto_exit_cloud and not context.tasker.stopping:
                    print("[MaaCraft] 正在安全退出云游戏以节省时长，等待人工扫码解锁...")
                    if self._exit_cloud_game_for_wait(context) and runner_handles_shell_sleep:
                        self.last_sleep_request = {
                            "action": "close_shell_and_stop",
                            "reason": str(exc),
                            "cycle_idx": cycle_idx,
                        }
                return CustomAction.RunResult(success=False)
            except Exception as exc:
                if context.tasker.stopping:
                    return CustomAction.RunResult(success=True)
                err_msg = str(exc)
                print(f"[MaaCraft] ⚠️ 本轮执行异常: {err_msg}")
                if runner_handles_shell_sleep and loop and not dry_run:
                    self.last_sleep_request = {
                        "action": "rebind_shell_and_retry",
                        "reason": err_msg,
                        "cycle_idx": cycle_idx,
                    }
                    return CustomAction.RunResult(success=True)
                return CustomAction.RunResult(success=False)
            cycle_idx += 1
            if not loop or dry_run:
                return CustomAction.RunResult(success=True)

            # 每轮实时重读 user_config，支持运行中在 GUI 设置页动态切换
            user_cfg = load_user_config()
            stash_full_retry = int(
                params.get("stash_full_retry_interval")
                or user_cfg.get("stash_full_retry_interval")
                or 1800
            )
            auto_exit_cloud = self._resolve_bool_setting(params, user_cfg, "auto_exit_cloud_on_wait", True)
            exit_min_wait = int(
                params.get("cloud_exit_min_wait")
                or user_cfg.get("cloud_exit_min_wait")
                or 600
            )
            wake_lead = int(
                params.get("cloud_wake_lead_seconds")
                or user_cfg.get("cloud_wake_lead_seconds")
                or 150
            )

            if remain_times:
                wait_sec = min(remain_times) + 30
            elif stash_full_deps:
                print(f"[MaaCraft] 所有可操作部门均因仓库满暂停，将在 {stash_full_retry // 60} 分钟后复检")
                wait_sec = stash_full_retry
            elif failed_deps:
                names = "、".join(DEPARTMENT_LABELS[d] for d in DEPARTMENTS if d in failed_deps)
                print(f"[MaaCraft] {names} 本轮候选均未成功，将在 {stash_full_retry // 60} 分钟后重试（避免无限滚动）")
                wait_sec = stash_full_retry
            else:
                wait_sec = 60

            if auto_exit_cloud and wait_sec >= exit_min_wait and not context.tasker.stopping:
                print(
                    f"[MaaCraft] 距下次收菜还需 {wait_sec // 3600}:{(wait_sec % 3600) // 60:02d}:{wait_sec % 60:02d} "
                    f"（>= {exit_min_wait // 60} 分钟），自动退出云游戏以节省时长..."
                )
                if self._last_cycle_image is not None:
                    try:
                        capture_path, _ = save_bgr_capture(
                            self._last_cycle_image,
                            "craft_overview",
                            os.environ.get("MAADF_ENV", "prod"),
                        )
                        print(f"[MaaCraft] 已保存等待前制造台总览截图: {capture_path}")
                    except Exception as exc:
                        print(f"[MaaCraft] ⚠️ 保存制造台总览截图失败: {exc}")
                if self._exit_cloud_game_for_wait(context):
                    sleep_sec = max(30, wait_sec - wake_lead)
                    if runner_handles_shell_sleep:
                        # 交由 maa_runner 关闭云游戏外壳并休眠，唤醒时再重新拉起干净外壳并重绑控制器
                        self.last_sleep_request = {
                            "action": "close_shell_and_sleep",
                            "sleep_sec": sleep_sec,
                            "wake_lead": wake_lead,
                            "cycle_idx": cycle_idx,
                        }
                        return CustomAction.RunResult(success=True)
                    self._sleep_while_exited(context, sleep_sec, wake_lead)
                    continue
                print("[MaaCraft] 未确认退回 START 主页，回退为在线保活等待")

            self._sleep_with_keepalive(context, wait_sec, keepalive_interval)

        return CustomAction.RunResult(success=True)
