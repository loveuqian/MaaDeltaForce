from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

import numpy as np
from PIL import Image

from launch_cloud_shell import instance_name

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def save_bgr_capture(img: np.ndarray, tag: str, env_name: str = "prod") -> tuple[Path, Path]:
    """按 capture_screen.py 约定保存 720p BGR 截帧：captures/[dev/]<实例名>_<tag>_<ts>.png 并更新 latest.png。"""
    captures_dir = PROJECT_ROOT / "captures" / ("dev" if env_name == "dev" else "")
    captures_dir.mkdir(parents=True, exist_ok=True)
    instance = re.sub(r'[\\/:*?"<>|]+', "_", instance_name())
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = captures_dir / f"{instance}_{tag}_{ts}.png"
    latest_path = captures_dir / "latest.png"

    # MaaFramework screencap 为 BGR 通道顺序，保存前转为 RGB 交给 Pillow 写盘
    rgb_img = Image.fromarray(img[:, :, ::-1], mode="RGB")
    rgb_img.save(str(archive_path), format="PNG")
    rgb_img.save(str(latest_path), format="PNG")
    return archive_path, latest_path
