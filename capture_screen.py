from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image
from maa.controller import (
    MaaWin32InputMethodEnum,
    MaaWin32ScreencapMethodEnum,
    Win32Controller,
)
from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from cdp_controller import CdpCloudController
from launch_cloud_shell import cloud_shell_window_regex
from maa_runner import find_target_hwnd


PROJECT_ROOT = Path(__file__).resolve().parent


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="使用 MaaFramework 后台截图并输出 720p OCR 坐标（支持 prod / dev 隔离）")
    parser.add_argument("tag", nargs="?", default="screen", help="截图命名前缀（如 mode_select / lobby / popup）")
    parser.add_argument("--env", choices=["prod", "dev"], default="prod", help="环境：prod 默认 Win32，dev 默认 CDP 9229")
    parser.add_argument("--controller", choices=["cloud", "cdp", "native"], default=None, help="覆盖控制器类型")
    parser.add_argument("--cdp-port", type=int, default=9229, help="CDP 调试端口 (默认: 9229)")
    parser.add_argument("--no-ocr", action="store_true", help="仅截图，不运行全屏 OCR 扫描")
    args = parser.parse_args()

    captures_dir = PROJECT_ROOT / "captures" / ("dev" if args.env == "dev" else "")
    captures_dir.mkdir(parents=True, exist_ok=True)
    log_dir = PROJECT_ROOT / "debug" / args.env
    log_dir.mkdir(parents=True, exist_ok=True)

    Toolkit.init_option(str(PROJECT_ROOT))
    Tasker.set_log_dir(str(log_dir))

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    if ctrl_mode == "cdp":
        print(f"[Capture][{args.env.upper()}] 通过 CDP 连接 127.0.0.1:{args.cdp_port}")
        ctrl = CdpCloudController(host="127.0.0.1", port=args.cdp_port)
    elif ctrl_mode == "cloud":
        win_regex = cloud_shell_window_regex(args.env)
        hwnd, cls, title = find_target_hwnd(r"^MaaEnd\.CloudShell$", win_regex)
        print(f"[Capture][{args.env.upper()}] 已匹配窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.PrintWindow,
            mouse_method=MaaWin32InputMethodEnum.PostMessage,
            keyboard_method=MaaWin32InputMethodEnum.PostMessage,
        )
    else:
        hwnd, cls, title = find_target_hwnd(r"^UnrealWindow$", r"三角洲行动")
        print(f"[Capture][{args.env.upper()}] 已匹配窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window,
            mouse_method=MaaWin32InputMethodEnum.Seize,
            keyboard_method=MaaWin32InputMethodEnum.Seize,
        )

    ctrl.set_screenshot_target_short_side(720)
    if not ctrl.post_connection().wait().succeeded:
        raise RuntimeError("MaaFramework 控制器连接失败")

    img_720 = ctrl.post_screencap().wait().get()
    if img_720 is None:
        raise RuntimeError("post_screencap() 返回 None")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = captures_dir / f"{args.tag}_{ts}.png"
    latest_path = captures_dir / "latest.png"

    # MaaFramework screencap 为 BGR 通道顺序，保存前转为 RGB 交给 Pillow 写盘
    rgb_img = Image.fromarray(img_720[:, :, ::-1], mode="RGB")
    rgb_img.save(str(archive_path), format="PNG")
    rgb_img.save(str(latest_path), format="PNG")
    print(f"[Capture][{args.env.upper()}] 截图成功 ({img_720.shape[1]}x{img_720.shape[0]}): {archive_path}")
    print(f"[Capture][{args.env.upper()}] 已更新 latest: {latest_path}")

    if not args.no_ocr:
        res = Resource()
        if not res.post_bundle(str(PROJECT_ROOT / "resource")).wait().succeeded:
            raise RuntimeError("加载 resource 失败")

        items: list[dict] = []

        class FullScan(CustomAction):
            def run(self, context, argv):
                detail = context.run_recognition(
                    "__FullOCR",
                    img_720,
                    pipeline_override={"__FullOCR": {"recognition": "OCR", "roi": [0, 0, 0, 0]}},
                )
                if detail and detail.all_results:
                    for r in detail.all_results:
                        box = getattr(r, "box", None)
                        txt = getattr(r, "text", "")
                        score = float(getattr(r, "score", 0.0))
                        if box is not None and txt:
                            if isinstance(box, (list, tuple)):
                                bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
                            else:
                                bx, by, bw, bh = int(box.x), int(box.y), int(box.w), int(box.h)
                            items.append(
                                {
                                    "text": txt,
                                    "score": round(score, 4),
                                    "box_720p": [bx, by, bw, bh],
                                }
                            )
                return CustomAction.RunResult(success=True)

        res.register_custom_action("__FullScan", FullScan())
        tasker = Tasker()
        tasker.bind(res, ctrl)
        tasker.post_task(
            "__FullScanEntry",
            {"__FullScanEntry": {"action": "Custom", "custom_action": "__FullScan"}},
        ).wait()

        items.sort(key=lambda x: (x["box_720p"][1], x["box_720p"][0]))
        ocr_json = captures_dir / "latest_ocr.json"
        ocr_json.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[OCR] 识别到 {len(items)} 处文本（已保存到 {ocr_json}）：")
        for it in items:
            print(f"  {it['box_720p']}  ({it['score']:.2f})  {it['text']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
