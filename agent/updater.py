"""MaaDeltaForce 轻量级自动更新模块（零外部依赖，适配 GitHub Releases + 国内加速镜像）。

核心特性：
- 语义化版本检测（自动读取 config/release_mode.json 或 interface.json）
- 支持 GitHub 直连与国内加速镜像自动回退（下载后强制 SHA-256 完整性校验）
- 智能选包：
  * 便携版优先使用轻量热更包 (*-app-update.zip，约 2-3 MB)，若检测到运行时 ABI 变更或无热更包则自动回退全量便携包
  * 安装版（存在 unins*.exe）自动使用 Inno Setup 安装包静默覆盖升级
  * 源码开发态仅提示并支持打开 Release 页面，避免破坏 git 工作区
- 便携版原地热替换通过脱离父进程的 PowerShell 脚本在主程序退出后执行，严格保留用户配置与云游戏登录态。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent.craft_service import PROJECT_ROOT

GITHUB_REPO = "loveuqian/MaaDeltaForce"
GITHUB_API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
USER_AGENT = "MaaDeltaForce-Updater/1.0"

# 默认公开 GitHub 加速前缀（所有文件下载后均强制 SHA-256 校验）
DEFAULT_MIRROR_PREFIXES: tuple[str, ...] = (
    "https://ghfast.top/",
    "https://gh-proxy.com/",
)

# 常见本机混合/HTTP 代理默认端口（Clash / Clash Verge Rev / v2rayN）
COMMON_LOCAL_PROXY_PORTS: tuple[int, ...] = (7890, 7897, 10809)


def _is_tcp_listening(host: str, port: int, timeout: float = 0.18) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _normalize_http_proxy(raw_proxy: str) -> str | None:
    p = str(raw_proxy or "").strip()
    if not p:
        return None
    if p.lower().startswith("socks"):
        # urllib 原生不支持 socks 协议，跳过避免 ProxyError
        return None
    if "://" not in p:
        p = "http://" + p
    parsed = urllib.parse.urlparse(p)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    # 若指向本机环回地址，快速确认端口在监听，避免残留死代理拖慢或阻断请求
    if parsed.hostname.lower() in ("127.0.0.1", "localhost", "::1"):
        if not _is_tcp_listening("127.0.0.1", port, timeout=0.25):
            return None
    return p


def detect_local_http_proxy(*, probe_common_ports: bool = True) -> str | None:
    """
    智能检测可用的本机 HTTP 代理：
    1. 优先读取环境变量与 Windows 系统代理（忽略不支持的 socks 协议与已关闭的本机死代理）；
    2. 若未开启系统代理，快速探测常见本地代理端口（7890 / 7897 / 10809）。
    """
    try:
        sys_proxies = urllib.request.getproxies() or {}
    except Exception:
        sys_proxies = {}

    for key in ("https", "http", "all"):
        cand = _normalize_http_proxy(sys_proxies.get(key, ""))
        if cand:
            return cand

    if probe_common_ports:
        for port in COMMON_LOCAL_PROXY_PORTS:
            if _is_tcp_listening("127.0.0.1", port, timeout=0.15):
                return f"http://127.0.0.1:{port}"
    return None


def build_url_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    """显式指定代理或显式禁用代理（ProxyHandler({}) 可彻底绕过系统死代理/SOCKS）。"""
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 便携版覆盖更新时严格保留的用户个人文件/目录（相对应用根目录，POSIX 小写）
PROTECTED_USER_PATHS: tuple[str, ...] = (
    "user_config.yaml",
    "config/gui_settings.json",
    "config/profit_exclude.json",
    "config/bench_state.json",
    "config/stash_alert.json",
    "config/profit_plan.json",
    "cloud-shell/cache",
    "cloud-shell/debug",
    "captures",
    "debug",
)

RELEASE_MODE_PATH = PROJECT_ROOT / "config" / "release_mode.json"
INTERFACE_JSON_PATH = PROJECT_ROOT / "interface.json"


@dataclass
class ReleaseAsset:
    name: str
    url: str
    size: int = 0


@dataclass
class UpdateInfo:
    current_version: str
    latest_version: str
    tag_name: str
    release_name: str
    release_notes: str
    html_url: str
    published_at: str
    install_mode: str  # portable | installer | dev
    is_update_available: bool
    preferred_asset: ReleaseAsset | None
    fallback_portable_asset: ReleaseAsset | None
    checksum_asset: ReleaseAsset | None
    package_kind: str  # app_update | portable | installer | none


def normalize_version(version: str) -> str:
    return str(version or "").strip().lstrip("vV")


def parse_version_tuple(version: str) -> tuple[int, ...]:
    cleaned = normalize_version(version)
    nums = re.findall(r"\d+", cleaned.split("-", 1)[0])
    if not nums:
        return (0, 0, 0)
    return tuple(int(n) for n in nums[:4])


def is_newer_version(latest: str, current: str) -> bool:
    lt = parse_version_tuple(latest)
    ct = parse_version_tuple(current)
    max_len = max(len(lt), len(ct))
    lt_pad = lt + (0,) * (max_len - len(lt))
    ct_pad = ct + (0,) * (max_len - len(ct))
    return lt_pad > ct_pad


def load_local_release_meta(app_root: Path = PROJECT_ROOT) -> dict[str, Any]:
    path = app_root / "config" / "release_mode.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def get_current_version(app_root: Path = PROJECT_ROOT) -> str:
    meta = load_local_release_meta(app_root)
    if meta.get("release") and meta.get("version"):
        return normalize_version(str(meta["version"]))
    iface = app_root / "interface.json"
    if iface.is_file():
        try:
            data = json.loads(iface.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version"):
                return normalize_version(str(data["version"]))
        except Exception:
            pass
    return "0.0.0"


def get_local_runtime_abi(app_root: Path = PROJECT_ROOT) -> str:
    meta = load_local_release_meta(app_root)
    return str(meta.get("runtime_abi") or "").strip()


def detect_install_mode(app_root: Path = PROJECT_ROOT) -> str:
    meta = load_local_release_meta(app_root)
    if not meta.get("release"):
        return "dev"
    if any(app_root.glob("unins*.exe")):
        return "installer"
    return "portable"


def format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "未知大小"
    mb = num_bytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.1f} MB"
    kb = num_bytes / 1024
    return f"{kb:.1f} KB"


def _build_route_plan(
    url: str,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    proxy_url: str | None = None,
) -> list[tuple[str, str | None, str]]:
    """
    构造 (target_url, proxy_or_None, label) 路由优先级列表：
    - 检测到可用本机代理（如 Clash 7890）且为 auto 模式时：优先走代理直连 GitHub，失败再回退无代理加速镜像；
    - 无本机代理且为 auto 模式时：优先无代理走国内加速镜像，失败再回退无代理直连 GitHub。
    """
    clean_url = url.strip()
    if not clean_url:
        return []
    routes: list[tuple[str, str | None, str]] = []
    seen: set[tuple[str, str | None]] = set()
    mode = (mirror_mode or "auto").strip().lower()

    def _add(target: str, prx: str | None, label: str) -> None:
        key = (target, prx)
        if key not in seen:
            seen.add(key)
            routes.append((target, prx, label))

    def _add_mirror(prefix: str, label: str) -> None:
        p = prefix.strip()
        if not p:
            return
        if not p.endswith("/"):
            p += "/"
        _add(p + clean_url, None, label)

    if mode == "direct":
        if proxy_url:
            _add(clean_url, proxy_url, "本机代理直连 GitHub")
        _add(clean_url, None, "GitHub 直连")
        return routes

    if mode == "custom" and custom_mirror.strip():
        _add_mirror(custom_mirror, "自定义镜像")
        if proxy_url:
            _add(clean_url, proxy_url, "本机代理直连 GitHub")
        _add(clean_url, None, "GitHub 直连")
        return routes

    # auto 智能模式
    if custom_mirror.strip():
        _add_mirror(custom_mirror, "自定义镜像")

    if proxy_url:
        _add(clean_url, proxy_url, "本机代理直连 GitHub")
        for idx, prefix in enumerate(DEFAULT_MIRROR_PREFIXES, start=1):
            _add_mirror(prefix, f"加速线路 #{idx}")
        _add(clean_url, None, "GitHub 直连")
    else:
        for idx, prefix in enumerate(DEFAULT_MIRROR_PREFIXES, start=1):
            _add_mirror(prefix, f"加速线路 #{idx}")
        _add(clean_url, None, "GitHub 直连")
    return routes


def _build_download_candidates(
    url: str,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
) -> list[str]:
    """保留兼容辅助函数：返回去重后的候选 URL 列表。"""
    urls: list[str] = []
    for target, _prx, _lbl in _build_route_plan(url, mirror_mode, custom_mirror, proxy_url=None):
        if target not in urls:
            urls.append(target)
    return urls


def _http_get_bytes(
    url: str,
    *,
    timeout: float = 15.0,
    accept: str = "*/*",
    proxy_url: str | None = None,
) -> bytes:
    opener = build_url_opener(proxy_url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
        },
        method="GET",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _select_assets(
    assets_raw: list[dict[str, Any]],
    install_mode: str,
) -> tuple[ReleaseAsset | None, ReleaseAsset | None, ReleaseAsset | None, str]:
    assets = [
        ReleaseAsset(
            name=str(a.get("name") or ""),
            url=str(a.get("browser_download_url") or ""),
            size=int(a.get("size") or 0),
        )
        for a in assets_raw
        if a.get("name") and a.get("browser_download_url")
    ]

    app_update = next((a for a in assets if a.name.lower().endswith("-app-update.zip")), None)
    portable_zip = next((a for a in assets if a.name.lower().endswith("-win64-portable.zip")), None)
    installer_exe = next((a for a in assets if a.name.lower().endswith(".exe") and "setup" in a.name.lower()), None)
    checksums = next((a for a in assets if a.name.lower() == "sha256sums.txt"), None)

    if install_mode == "installer":
        if installer_exe:
            return installer_exe, portable_zip, checksums, "installer"
        if app_update:
            return app_update, portable_zip, checksums, "app_update"
        if portable_zip:
            return portable_zip, None, checksums, "portable"
        return None, None, checksums, "none"

    if install_mode == "portable":
        if app_update:
            return app_update, portable_zip, checksums, "app_update"
        if portable_zip:
            return portable_zip, None, checksums, "portable"
        if installer_exe:
            return installer_exe, None, checksums, "installer"
        return None, None, checksums, "none"

    # dev mode: 仅展示信息，首选轻量包或便携包供展示大小
    preferred = app_update or portable_zip or installer_exe
    kind = "app_update" if preferred is app_update else ("portable" if preferred is portable_zip else "installer")
    return preferred, portable_zip, checksums, kind if preferred else "none"


def _fetch_latest_via_web_fallback(
    *,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    proxy_url: str | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """当 api.github.com 触发 403 限流或不可达时，通过 releases/latest 重定向或镜像 raw interface.json 无限制获取版本信息。"""
    latest_url = f"https://github.com/{GITHUB_REPO}/releases/latest"
    tag_name = ""
    html_url = GITHUB_RELEASES_PAGE

    # 1. 尝试通过本机代理或直连访问 releases/latest 获取跳转后的 /releases/tag/<tag>
    last_err: Exception | None = None
    proxy_attempts: list[str | None] = [proxy_url, None] if proxy_url else [None]
    for prx in proxy_attempts:
        if tag_name:
            break
        opener = build_url_opener(prx)
        for accept_hdr in ("application/json", "text/html"):
            try:
                req = urllib.request.Request(
                    latest_url,
                    headers={"User-Agent": USER_AGENT, "Accept": accept_hdr},
                    method="GET",
                )
                with opener.open(req, timeout=timeout) as resp:
                    final_url = resp.geturl()
                    body = resp.read().decode("utf-8", errors="replace")
                if accept_hdr == "application/json":
                    try:
                        j = json.loads(body)
                        if isinstance(j, dict) and j.get("tag_name"):
                            tag_name = str(j["tag_name"]).strip()
                            html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
                            break
                    except Exception:
                        pass
                m = re.search(r"/releases/tag/([^/?#\s]+)", final_url)
                if m:
                    tag_name = m.group(1).strip()
                    html_url = final_url
                    break
            except Exception as exc:
                last_err = exc

    # 1b. 若无代理用户连 github.com 也无法直连，通过国内镜像读取 main/interface.json 中的版本号
    if not tag_name:
        raw_iface_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/interface.json"
        for target_url, prx, _lbl in _build_route_plan(raw_iface_url, mirror_mode, custom_mirror, proxy_url):
            try:
                raw_json = _http_get_bytes(target_url, timeout=8.0, proxy_url=prx)
                iface = json.loads(raw_json.decode("utf-8"))
                ver_str = str(iface.get("version") or "").strip()
                if ver_str:
                    tag_name = ver_str if ver_str.startswith("v") else f"v{ver_str}"
                    html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
                    break
            except Exception as exc:
                last_err = exc

    if not tag_name:
        raise RuntimeError(f"无法获取最新版本标签: {last_err}")

    ver = normalize_version(tag_name)
    dl_base = f"https://github.com/{GITHUB_REPO}/releases/download/{tag_name}"

    # 2. 通过 SHA256SUMS.txt 探测当前 Release 实际存在的附件列表（支持代理/镜像智能择优）
    checksum_url = f"{dl_base}/SHA256SUMS.txt"
    sums = fetch_checksums(
        ReleaseAsset(name="SHA256SUMS.txt", url=checksum_url),
        mirror_mode=mirror_mode,
        custom_mirror=custom_mirror,
        proxy_url=proxy_url,
        timeout=timeout,
    )

    assets_raw: list[dict[str, Any]] = []
    if sums:
        for fname in sums:
            assets_raw.append({"name": fname, "browser_download_url": f"{dl_base}/{fname}", "size": 0})
        assets_raw.append({"name": "SHA256SUMS.txt", "browser_download_url": checksum_url, "size": 0})
    else:
        for fname in (
            f"DeltaForceMaa-v{ver}-app-update.zip",
            f"DeltaForceMaa-v{ver}-win64-portable.zip",
            f"MaaDeltaForce-Setup-v{ver}-win64.exe",
            "SHA256SUMS.txt",
        ):
            assets_raw.append({"name": fname, "browser_download_url": f"{dl_base}/{fname}", "size": 0})

    # 3. 尝试拉取随 Release 附带的 RELEASE_NOTES.md
    notes = ""
    for target_url, prx, _lbl in _build_route_plan(f"{dl_base}/RELEASE_NOTES.md", mirror_mode, custom_mirror, proxy_url):
        try:
            raw_md = _http_get_bytes(target_url, timeout=8.0, proxy_url=prx).decode("utf-8", errors="replace").strip()
            if raw_md and not raw_md.lstrip().startswith("<!DOCTYPE"):
                notes = raw_md
                break
        except Exception:
            continue
    if not notes:
        notes = f"### MaaDeltaForce {tag_name}\n\n已检测到新版本 `{tag_name}`，可点击下方按钮下载更新或查看完整发布页。"

    return {
        "tag_name": tag_name,
        "name": f"MaaDeltaForce {tag_name}",
        "body": notes,
        "html_url": html_url,
        "published_at": "",
        "assets": assets_raw,
    }


def check_for_updates(
    *,
    app_root: Path = PROJECT_ROOT,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    timeout: float = 12.0,
) -> UpdateInfo:
    """查询 GitHub 最新 Release 并与当前版本比较（自动识别 Clash 等本机代理，API 限流或无代理时无缝回退）。"""
    current_ver = get_current_version(app_root)
    install_mode = detect_install_mode(app_root)
    proxy_url = detect_local_http_proxy()

    data: dict[str, Any] | None = None
    for prx in ([proxy_url, None] if proxy_url else [None]):
        try:
            raw = _http_get_bytes(
                GITHUB_API_LATEST,
                timeout=timeout,
                accept="application/vnd.github+json",
                proxy_url=prx,
            )
            data = json.loads(raw.decode("utf-8"))
            break
        except Exception:
            continue

    if data is None:
        data = _fetch_latest_via_web_fallback(
            mirror_mode=mirror_mode,
            custom_mirror=custom_mirror,
            proxy_url=proxy_url,
            timeout=timeout,
        )

    tag_name = str(data.get("tag_name") or "").strip()
    latest_ver = normalize_version(tag_name)
    release_name = str(data.get("name") or f"MaaDeltaForce {tag_name}").strip()
    release_notes = str(data.get("body") or "").strip()
    html_url = str(data.get("html_url") or GITHUB_RELEASES_PAGE).strip()
    published_at = str(data.get("published_at") or "").strip()

    preferred, fallback_portable, checksums, pkg_kind = _select_assets(
        data.get("assets") or [],
        install_mode,
    )

    return UpdateInfo(
        current_version=current_ver,
        latest_version=latest_ver,
        tag_name=tag_name or f"v{latest_ver}",
        release_name=release_name,
        release_notes=release_notes,
        html_url=html_url,
        published_at=published_at,
        install_mode=install_mode,
        is_update_available=bool(latest_ver and is_newer_version(latest_ver, current_ver)),
        preferred_asset=preferred,
        fallback_portable_asset=fallback_portable,
        checksum_asset=checksums,
        package_kind=pkg_kind,
    )


def parse_sha256sums(content: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in content.splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if m:
            result[m.group(2).strip()] = m.group(1).lower()
    return result


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 256)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def fetch_checksums(
    checksum_asset: ReleaseAsset | None,
    *,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    proxy_url: str | None = None,
    timeout: float = 12.0,
) -> dict[str, str]:
    if checksum_asset is None:
        return {}
    if proxy_url is None:
        proxy_url = detect_local_http_proxy()
    for url, prx, _lbl in _build_route_plan(checksum_asset.url, mirror_mode, custom_mirror, proxy_url):
        try:
            raw = _http_get_bytes(url, timeout=timeout, proxy_url=prx)
            parsed = parse_sha256sums(raw.decode("utf-8", errors="replace"))
            if parsed:
                return parsed
        except Exception:
            continue
    return {}


def download_asset(
    asset: ReleaseAsset,
    dest_path: Path,
    *,
    expected_sha256: str = "",
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    proxy_url: str | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    timeout: float = 20.0,
) -> Path:
    """下载 Release 附件，自动识别本机代理并按最优路线回退，支持进度回调与 SHA-256 强制校验。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    if proxy_url is None:
        proxy_url = detect_local_http_proxy()
    routes = _build_route_plan(asset.url, mirror_mode, custom_mirror, proxy_url)
    last_err: Exception | None = None

    for url, prx, source_label in routes:
        if cancel_check and cancel_check():
            raise RuntimeError("用户已取消下载")
        try:
            opener = build_url_opener(prx)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with opener.open(req, timeout=timeout) as resp:
                total = int(resp.headers.get("Content-Length") or asset.size or 0)
                downloaded = 0
                if progress_cb:
                    progress_cb(0, total, f"正在通过 {source_label} 下载 {asset.name}...")
                with tmp_path.open("wb") as out:
                    while True:
                        if cancel_check and cancel_check():
                            raise RuntimeError("用户已取消下载")
                        chunk = resp.read(1024 * 64)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            progress_cb(downloaded, total, f"正在下载 {asset.name}（{source_label}）...")

            # 基础完整性检查（防镜像返回 HTML 错误页）
            if asset.size > 0 and tmp_path.stat().st_size < min(1024, asset.size):
                raise RuntimeError("下载文件体积异常偏小")

            if expected_sha256:
                if progress_cb:
                    progress_cb(1, 1, "正在校验 SHA-256 完整性...")
                actual = compute_sha256(tmp_path)
                if actual != expected_sha256.lower():
                    raise RuntimeError(
                        f"SHA-256 校验失败（期望 {expected_sha256[:12]}...，实际 {actual[:12]}...）"
                    )
            elif dest_path.suffix.lower() == ".zip":
                with zipfile.ZipFile(tmp_path, "r") as zf:
                    bad = zf.testzip()
                    if bad is not None:
                        raise RuntimeError(f"压缩包损坏: {bad}")
            elif dest_path.suffix.lower() == ".exe":
                with tmp_path.open("rb") as f:
                    if f.read(2) != b"MZ":
                        raise RuntimeError("下载的安装包格式无效（非 PE 可执行文件）")

            if dest_path.exists():
                dest_path.unlink()
            tmp_path.replace(dest_path)
            return dest_path
        except Exception as exc:
            last_err = exc
            tmp_path.unlink(missing_ok=True)
            if "用户已取消" in str(exc):
                raise
            continue

    raise RuntimeError(f"下载 {asset.name} 失败：{last_err}")


def extract_zip_to_staging(zip_path: Path, staging_dir: Path) -> Path:
    """解压更新 ZIP，并自动剥离全量便携包的单层外包目录，返回对齐应用根目录的内容路径。"""
    if staging_dir.exists():
        shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(staging_dir)

    children = [p for p in staging_dir.iterdir()]
    if len(children) == 1 and children[0].is_dir():
        inner = children[0]
        if (inner / "gui_app.py").is_file() or (inner / "config" / "release_mode.json").is_file():
            return inner
    return staging_dir


def is_app_update_compatible(extracted_root: Path, app_root: Path = PROJECT_ROOT) -> tuple[bool, str]:
    """校验轻量热更包的 runtime_abi 是否与本地运行环境兼容。"""
    local_abi = get_local_runtime_abi(app_root)
    new_meta = load_local_release_meta(extracted_root)
    new_abi = str(new_meta.get("runtime_abi") or "").strip()

    if not (app_root / "runtime" / "python.exe").is_file():
        return False, "当前目录缺少本地嵌入式 runtime，需要全量包"
    if not (app_root / "resource" / "model" / "ocr").is_dir():
        return False, "当前目录缺少本地 OCR 模型，需要全量包"
    if local_abi and new_abi and local_abi != new_abi:
        return False, f"运行环境已升级（本地 {local_abi} -> 新版 {new_abi}），自动切换全量更新包"
    return True, "运行环境兼容，可执行快速热更新"


def is_protected_relative_path(rel_posix: str) -> bool:
    norm = rel_posix.replace("\\", "/").strip("/").lower()
    for protected in PROTECTED_USER_PATHS:
        p = protected.lower()
        if norm == p or norm.startswith(p + "/"):
            return True
    return False


def prepare_and_download_update(
    info: UpdateInfo,
    *,
    app_root: Path = PROJECT_ROOT,
    mirror_mode: str = "auto",
    custom_mirror: str = "",
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, Path]:
    """
    下载并准备好待安装的更新。
    返回 (apply_mode, payload_path):
      - ("installer", setup_exe_path)
      - ("portable_dir", extracted_content_root)
    """
    if info.install_mode == "dev":
        raise RuntimeError("当前为源码开发环境，请使用 git pull 或前往 Releases 页面手动下载")
    if info.preferred_asset is None:
        raise RuntimeError("该 Release 未提供可用的 Windows 更新包")

    work_dir = Path(tempfile.gettempdir()) / "MaaDeltaForce_Update" / info.tag_name
    work_dir.mkdir(parents=True, exist_ok=True)

    if progress_cb:
        progress_cb(0, 0, "正在获取 SHA-256 校验清单...")
    checksums = fetch_checksums(
        info.checksum_asset,
        mirror_mode=mirror_mode,
        custom_mirror=custom_mirror,
    )

    asset = info.preferred_asset
    pkg_kind = info.package_kind

    dl_path = download_asset(
        asset,
        work_dir / asset.name,
        expected_sha256=checksums.get(asset.name, ""),
        mirror_mode=mirror_mode,
        custom_mirror=custom_mirror,
        progress_cb=progress_cb,
        cancel_check=cancel_check,
    )

    if pkg_kind == "installer":
        return "installer", dl_path

    if progress_cb:
        progress_cb(1, 1, "正在解压更新文件...")
    extracted_root = extract_zip_to_staging(dl_path, work_dir / "extracted")

    # 若使用的是 2-3MB 轻量热更包，校验 runtime_abi 兼容性；不兼容则自动回退全量便携包
    if pkg_kind == "app_update":
        ok, reason = is_app_update_compatible(extracted_root, app_root)
        if not ok:
            if info.fallback_portable_asset is None:
                raise RuntimeError(f"{reason}，但当前 Release 缺少全量便携包")
            if progress_cb:
                progress_cb(0, 0, f"{reason}，正在下载全量便携包...")
            fb = info.fallback_portable_asset
            fb_path = download_asset(
                fb,
                work_dir / fb.name,
                expected_sha256=checksums.get(fb.name, ""),
                mirror_mode=mirror_mode,
                custom_mirror=custom_mirror,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
            if progress_cb:
                progress_cb(1, 1, "正在解压全量更新包...")
            extracted_root = extract_zip_to_staging(fb_path, work_dir / "extracted_full")

    return "portable_dir", extracted_root


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_installer_update(setup_exe: Path) -> None:
    """启动 Inno Setup 静默覆盖安装程序（由安装程序负责等待关闭与重启）。"""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        [
            str(setup_exe),
            "/SILENT",
            "/CLOSEAPPLICATIONS",
            "/RESTARTAPPLICATIONS",
        ],
        cwd=str(setup_exe.parent),
        creationflags=flags,
        close_fds=True,
    )


def launch_portable_update_script(
    extracted_root: Path,
    *,
    app_root: Path = PROJECT_ROOT,
    wait_pid: int | None = None,
    relaunch_exe: Path | None = None,
    relaunch_after: bool = True,
) -> Path:
    """
    生成并脱离父进程启动 PowerShell 原地热替换脚本：
    1. 等待当前进程退出释放文件锁；
    2. 复制更新文件到 app_root，严格跳过 PROTECTED_USER_PATHS；
    3. 自动重启 DeltaForceMaa.exe 并清理临时解压目录。
    """
    pid = int(wait_pid if wait_pid is not None else os.getpid())
    relaunch_args = ""
    if not relaunch_after:
        target_exe_str = ""
    elif relaunch_exe is not None:
        target_exe_str = str(relaunch_exe.resolve())
    else:
        launcher_exe = app_root / "DeltaForceMaa.exe"
        if launcher_exe.is_file():
            target_exe_str = str(launcher_exe.resolve())
        else:
            pyw = app_root / "runtime" / "pythonw.exe"
            target_exe_str = str(pyw.resolve()) if pyw.is_file() else str(Path(sys.executable).resolve())
            relaunch_args = str((app_root / "gui_app.py").resolve())

    work_dir = extracted_root.parent
    script_path = work_dir / "_apply_update.ps1"
    log_path = work_dir / "apply_update.log"
    protected_literal = ", ".join(_ps_quote(p) for p in PROTECTED_USER_PATHS)

    script_body = f"""$ErrorActionPreference = 'Continue'
$OldPid = {pid}
$SrcDir = {_ps_quote(str(extracted_root.resolve()))}
$DstDir = {_ps_quote(str(app_root.resolve()))}
$RelaunchExe = {_ps_quote(target_exe_str)}
$RelaunchArgs = {_ps_quote(relaunch_args)}
$WorkDir = {_ps_quote(str(work_dir.resolve()))}
$LogFile = {_ps_quote(str(log_path.resolve()))}
$Protected = @({protected_literal})

function Write-Log([string]$Msg) {{
    $ts = Get-Date -Format 'HH:mm:ss'
    "[$ts] $Msg" | Out-File -FilePath $LogFile -Append -Encoding utf8
}}

Write-Log "Start update: PID=$OldPid Src=$SrcDir Dst=$DstDir"

# 1. 等待旧进程退出释放文件锁
for ($i = 0; $i -lt 40; $i++) {{
    $proc = Get-Process -Id $OldPid -ErrorAction SilentlyContinue
    if (-not $proc) {{ break }}
    Start-Sleep -Milliseconds 500
}}
Start-Sleep -Milliseconds 400

function Test-Protected([string]$RelPosix) {{
    $norm = $RelPosix.Replace('\\', '/').Trim('/').ToLowerInvariant()
    foreach ($p in $Protected) {{
        if ($norm -eq $p -or $norm.StartsWith($p + '/')) {{ return $true }}
    }}
    return $false
}}

# 2. 复制文件并跳过受保护的个人配置/缓存
$files = Get-ChildItem -Path $SrcDir -Recurse -File
$copied = 0
$skipped = 0
foreach ($f in $files) {{
    $rel = $f.FullName.Substring($SrcDir.Length).TrimStart('\\', '/')
    if (Test-Protected $rel) {{
        $skipped++
        continue
    }}
    $dstFile = Join-Path $DstDir $rel
    $dstParent = Split-Path -Parent $dstFile
    if (-not (Test-Path $dstParent)) {{
        New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
    }}
    $ok = $false
    for ($retry = 0; $retry -lt 6; $retry++) {{
        try {{
            Copy-Item -Path $f.FullName -Destination $dstFile -Force -ErrorAction Stop
            $ok = $true
            break
        }} catch {{
            Start-Sleep -Milliseconds 400
        }}
    }}
    if ($ok) {{
        $copied++
    }} else {{
        Write-Log "WARN failed to copy: $rel"
    }}
}}
Write-Log "Copy finished: copied=$copied skipped=$skipped"

# 3. 重启主程序
if ($RelaunchExe -and (Test-Path $RelaunchExe)) {{
    try {{
        if ($RelaunchArgs) {{
            Start-Process -FilePath $RelaunchExe -ArgumentList @($RelaunchArgs) -WorkingDirectory $DstDir
        }} else {{
            Start-Process -FilePath $RelaunchExe -WorkingDirectory $DstDir
        }}
        Write-Log "Relaunched: $RelaunchExe $RelaunchArgs"
    }} catch {{
        Write-Log "ERROR relaunch failed: $_"
    }}
}}

# 4. 清理临时解压目录（保留日志供必要时排障）
try {{
    Remove-Item -Path $SrcDir -Recurse -Force -ErrorAction SilentlyContinue
}} catch {{}}
"""
    script_path.write_text(script_body, encoding="utf-8-sig")

    # 注意：Windows 上 CREATE_NO_WINDOW 与 DETACHED_PROCESS 互斥，不可同时传入
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        cwd=str(work_dir),
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    return script_path
