from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = PROJECT_ROOT / "tools"
LAUNCHER_DIR = TOOLS_DIR / "launcher"
BUILD_CACHE_DIR = TOOLS_DIR / "build_cache"
RELEASE_DIR = PROJECT_ROOT / "release"

PYTHON_EMBED_VERSION = "3.11.9"
PYTHON_EMBED_URLS = [
    f"https://mirrors.huaweicloud.com/python/{PYTHON_EMBED_VERSION}/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
    f"https://npmmirror.com/mirrors/python/{PYTHON_EMBED_VERSION}/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
    f"https://www.python.org/ftp/python/{PYTHON_EMBED_VERSION}/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
]
PYPI_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"

# 需要从 PySide6 裁剪的无用大体积文件/目录（仅保留 QtCore/QtGui/QtWidgets/QtSvg/QtSvgWidgets/QtXml）
PYSIDE_PRUNE_DIRS = [
    "qml",
    "examples",
    "include",
    "typesystems",
    "metatypes",
    "glue",
    "scripts",
    "Qt/qml",
    "plugins/qmltooling",
    "plugins/sceneparsers",
    "plugins/geometryloaders",
    "plugins/multimedia",
    "plugins/sqldrivers",
    "plugins/position",
    "plugins/sensors",
    "plugins/texttospeech",
    "plugins/webview",
    "plugins/canbus",
]

PYSIDE_PRUNE_GLOBS = [
    "Qt6Qml*.dll",
    "Qt6Quick*.dll",
    "Qt6Designer*.dll",
    "Qt6Help*.dll",
    "Qt6Test*.dll",
    "Qt6Sql*.dll",
    "Qt6Multimedia*.dll",
    "Qt6DBus*.dll",
    "Qt6Charts*.dll",
    "Qt6Pdf*.dll",
    "Qt6WebEngine*.dll",
    "Qt6WebSockets*.dll",
    "Qt6WebChannel*.dll",
    "Qt6Positioning*.dll",
    "Qt6Sensors*.dll",
    "Qt6SerialPort*.dll",
    "Qt6Bluetooth*.dll",
    "Qt6Nfc*.dll",
    "Qt6RemoteObjects*.dll",
    "Qt6StateMachine*.dll",
    "Qt6PrintSupport*.dll",
    "Qt6Concurrent*.dll",
    "Qt6ShaderTools*.dll",
    "Qt6Labs*.dll",
    "QtQml*.pyd",
    "QtQuick*.pyd",
    "QtTest*.pyd",
    "QtSql*.pyd",
    "QtDBus*.pyd",
    "QtPrintSupport*.pyd",
    "QtConcurrent*.pyd",
    "QtOpenGL*.pyd",
    "QtNetwork*.pyd",
    "QtStateMachine*.pyd",
    "QtDesigner*.pyd",
    "QtHelp*.pyd",
    "QtUiTools*.pyd",
    "QtMultimedia*.pyd",
    "QtWeb*.pyd",
    "Qt3D*.pyd",
    "designer.exe",
    "linguist.exe",
    "assistant.exe",
    "lrelease.exe",
    "lupdate.exe",
    "qmllint.exe",
    "qmlformat.exe",
    "qmlls.exe",
    "uic.exe",
    "rcc.exe",
    "balsam*.exe",
    "qsb.exe",
    "svgtoqml.exe",
    "pyside6-*.exe",
    "*.pyi",
    "*.pdb",
]


def _human_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def _dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def download_embed_python() -> Path:
    BUILD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = BUILD_CACHE_DIR / f"python-{PYTHON_EMBED_VERSION}-embed-amd64.zip"
    if zip_path.is_file() and zip_path.stat().st_size > 5_000_000:
        print(f"[Build] 复用已缓存的嵌入式 Python: {zip_path.name}")
        return zip_path

    # GitHub Actions 等海外环境优先直连 python.org 官方源
    urls = list(reversed(PYTHON_EMBED_URLS)) if os.environ.get("GITHUB_ACTIONS") else list(PYTHON_EMBED_URLS)
    last_err: Exception | None = None
    for url in urls:
        print(f"[Build] 正在下载嵌入式 Python {PYTHON_EMBED_VERSION}: {url}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "DeltaForceMaa-Builder/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            if len(data) < 5_000_000:
                raise RuntimeError(f"下载体积异常: {len(data)} bytes")
            zip_path.write_bytes(data)
            print(f"[Build] 下载完成 ({_human_size(len(data))})")
            return zip_path
        except Exception as exc:
            print(f"[Build] 镜像失败，尝试下一个源: {exc}")
            last_err = exc
    raise RuntimeError(f"无法下载嵌入式 Python {PYTHON_EMBED_VERSION}: {last_err}")


def setup_embedded_runtime(stage_dir: Path, embed_zip: Path, index_url: str) -> Path:
    runtime_dir = stage_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)

    print(f"[Build] 解压嵌入式 Python 到 {runtime_dir} ...")
    with zipfile.ZipFile(embed_zip, "r") as zf:
        zf.extractall(runtime_dir)

    # 写入 python311._pth：启用 site + 加载上级项目目录 + site-packages + pywin32 路径
    pth_files = list(runtime_dir.glob("python*._pth"))
    if not pth_files:
        raise FileNotFoundError(f"未在 {runtime_dir} 中找到 python*._pth")
    pth_file = pth_files[0]
    zip_name = next((p.name for p in runtime_dir.glob("python*.zip")), "python311.zip")
    pth_content = "\n".join(
        [
            zip_name,
            ".",
            "..",
            "Lib/site-packages",
            "Lib/site-packages/win32",
            "Lib/site-packages/win32/lib",
            "Lib/site-packages/Pythonwin",
            "import site",
            "",
        ]
    )
    pth_file.write_text(pth_content, encoding="utf-8")

    site_packages = runtime_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)

    uv_exe = shutil.which("uv")
    if not uv_exe:
        raise RuntimeError("未找到 uv 命令，请先安装 uv 或将其加入 PATH")

    req_file = PROJECT_ROOT / "requirements-release.txt"
    print("[Build] 使用 uv 安装精简发布依赖到内置 runtime/Lib/site-packages ...")
    cmd_base = [
        uv_exe,
        "pip",
        "install",
        "--target",
        str(site_packages),
        "--python-version",
        "3.11",
        "--python-platform",
        "x86_64-pc-windows-msvc",
        "--default-index",
        index_url,
    ]
    subprocess.run(cmd_base + ["-r", str(req_file)], check=True, cwd=str(PROJECT_ROOT))

    # 关键瘦身：使用 --no-deps 安装 PySide6-Fluent-Widgets，避免拉入 126MB 的 PySide6-WebEngine 与 PySide6-Pdf
    print("[Build] 安装 PySide6-Fluent-Widgets (--no-deps 跳过 WebEngine/PDF) ...")
    subprocess.run(cmd_base + ["--no-deps", "PySide6-Fluent-Widgets>=1.10.0"], check=True, cwd=str(PROJECT_ROOT))

    # 复制 pywin32 系统 DLL 到 runtime/ 根目录，确保嵌入式 Python 无条件找到 pywintypes311.dll
    pywin32_sys = site_packages / "pywin32_system32"
    if pywin32_sys.is_dir():
        for dll in pywin32_sys.glob("*.dll"):
            shutil.copy2(dll, runtime_dir / dll.name)

    bundled_vc = bundle_msvc_runtime(runtime_dir)
    print(f"[Build] 已内置 VC++ x64 运行库 DLL ({len(bundled_vc)} 个): {', '.join(bundled_vc)}")
    return runtime_dir


def bundle_msvc_runtime(runtime_dir: Path, *, search_system32: bool = True) -> list[str]:
    """为嵌入式 runtime 补齐 C++ 运行库 DLL（不覆盖嵌入式 Python 自带的 vcruntime140*.dll）。"""
    site_packages = runtime_dir / "Lib" / "site-packages"
    pyside_dir = site_packages / "PySide6"
    maa_bin_dir = site_packages / "maa" / "bin"
    search_dirs: list[Path] = []
    if pyside_dir.is_dir():
        search_dirs.append(pyside_dir)
    if search_system32:
        sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        if sys32.is_dir():
            search_dirs.append(sys32)

    vc_dll_names = (
        "msvcp140.dll",
        "msvcp140_1.dll",
        "msvcp140_2.dll",
        "msvcp140_atomic_wait.dll",
        "msvcp140_codecvt_ids.dll",
        "concrt140.dll",
    )
    bundled: list[str] = []
    for dll_name in vc_dll_names:
        src_dll = next((d / dll_name for d in search_dirs if (d / dll_name).is_file()), None)
        if src_dll is None:
            continue
        dst_runtime = runtime_dir / dll_name
        if not dst_runtime.is_file():
            shutil.copy2(src_dll, dst_runtime)
        if maa_bin_dir.is_dir() and not (maa_bin_dir / dll_name).is_file():
            shutil.copy2(src_dll, maa_bin_dir / dll_name)
        bundled.append(dll_name)

    if not (runtime_dir / "msvcp140.dll").is_file():
        raise FileNotFoundError(f"发布构建缺少必需的 msvcp140.dll（已搜索: {[str(d) for d in search_dirs]}）")
    return bundled


def prune_runtime(runtime_dir: Path) -> None:
    site_packages = runtime_dir / "Lib" / "site-packages"
    before = _dir_size(runtime_dir)

    pyside_dir = site_packages / "PySide6"
    if pyside_dir.is_dir():
        for rel in PYSIDE_PRUNE_DIRS:
            target = pyside_dir / rel
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        for pat in PYSIDE_PRUNE_GLOBS:
            for p in pyside_dir.glob(pat):
                if p.is_file():
                    p.unlink(missing_ok=True)
        # 仅保留中英文 Qt 翻译文件
        trans_dir = pyside_dir / "translations"
        if trans_dir.is_dir():
            for qm in trans_dir.glob("*.qm"):
                if not (qm.name.startswith("qtbase_zh_CN") or qm.name.startswith("qt_zh_CN") or qm.name.startswith("qtbase_en")):
                    qm.unlink(missing_ok=True)

    # 清理 shiboken6 / PySide6 / 通用包中的 .pyi、__pycache__ 与测试目录
    for cache_dir in list(site_packages.rglob("__pycache__")):
        shutil.rmtree(cache_dir, ignore_errors=True)
    for pyi in list(site_packages.rglob("*.pyi")):
        pyi.unlink(missing_ok=True)

    after = _dir_size(runtime_dir)
    print(f"[Build] 运行时瘦身完成: {_human_size(before)} -> {_human_size(after)} (减少 {_human_size(before - after)})")


def compile_native_launcher(stage_dir: Path) -> Path:
    gcc = shutil.which("gcc")
    windres = shutil.which("windres")
    if not gcc or not windres:
        raise RuntimeError("未找到 MinGW gcc / windres，无法编译 DeltaForceMaa.exe 启动器")

    BUILD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    res_obj = BUILD_CACHE_DIR / "launcher_res.o"
    out_exe = stage_dir / "DeltaForceMaa.exe"

    print("[Build] 编译原生 Win32 启动器 DeltaForceMaa.exe (内嵌图标 + DPI/UTF-8 Manifest) ...")
    subprocess.run(
        [windres, str(LAUNCHER_DIR / "launcher.rc"), "-O", "coff", "-o", str(res_obj)],
        check=True,
        cwd=str(LAUNCHER_DIR),
    )
    subprocess.run(
        [
            gcc,
            "-O2",
            "-s",
            "-mwindows",
            "-municode",
            "-static",
            "-static-libgcc",
            str(LAUNCHER_DIR / "launcher.c"),
            str(res_obj),
            "-o",
            str(out_exe),
        ],
        check=True,
        cwd=str(LAUNCHER_DIR),
    )
    print(f"[Build] 启动器编译完成: {out_exe} ({_human_size(out_exe.stat().st_size)})")
    return out_exe


def compute_runtime_abi() -> str:
    """基于嵌入式 Python 版本与 requirements-release.txt 生成运行时 ABI 指纹，供增量热更判断兼容性。"""
    req_file = PROJECT_ROOT / "requirements-release.txt"
    req_bytes = req_file.read_bytes() if req_file.is_file() else b""
    digest = hashlib.sha256(f"{PYTHON_EMBED_VERSION}\n".encode("utf-8") + req_bytes).hexdigest()[:8]
    py_tag = PYTHON_EMBED_VERSION.replace(".", "")
    return f"py{py_tag}-{digest}"


def copy_project_files(stage_dir: Path, version: str) -> None:
    print("[Build] 复制程序代码、Pipeline 资源、OCR 模型与云游戏外壳（自动剥离个人登录缓存与调试文件）...")
    ignore_py = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
    ignore_res = shutil.ignore_patterns(
        "__pycache__",
        "*.pyc",
        "*.pyo",
        ".DS_Store",
        "social_preview_*",
        "maadf_mascot_2k.png",
    )

    root_files = [
        "gui_app.py",
        "maa_runner.py",
        "capture_screen.py",
        "cdp_controller.py",
        "launch_cloud_shell.py",
        "fetch_crafting_profits.py",
        "config.yaml",
        "interface.json",
        "LICENSE",
        "README.md",
    ]
    for fname in root_files:
        src = PROJECT_ROOT / fname
        if src.is_file():
            shutil.copy2(src, stage_dir / fname)

    for dname in ("gui", "agent"):
        shutil.copytree(PROJECT_ROOT / dname, stage_dir / dname, ignore=ignore_py, dirs_exist_ok=True)
    shutil.copytree(PROJECT_ROOT / "resource", stage_dir / "resource", ignore=ignore_res, dirs_exist_ok=True)

    # 云游戏外壳：仅复制程序与注入脚本，绝不复制 cache/ 或 debug/（防泄露登录态）
    cs_dst = stage_dir / "cloud-shell"
    cs_dst.mkdir(parents=True, exist_ok=True)
    for fname in ("maaend-cloud.exe", "start_inject.js"):
        src = PROJECT_ROOT / "cloud-shell" / fname
        if src.is_file():
            shutil.copy2(src, cs_dst / fname)

    # 配置目录：复制 maa_option.json、默认排除表，并写入正式发布标识 release_mode.json
    cfg_dst = stage_dir / "config"
    cfg_dst.mkdir(parents=True, exist_ok=True)
    maa_opt = PROJECT_ROOT / "config" / "maa_option.json"
    if maa_opt.is_file():
        shutil.copy2(maa_opt, cfg_dst / "maa_option.json")
    exc_src = PROJECT_ROOT / "config" / "profit_exclude.json"
    if exc_src.is_file():
        shutil.copy2(exc_src, cfg_dst / "profit_exclude.json")
    runtime_abi = compute_runtime_abi()
    (cfg_dst / "release_mode.json").write_text(
        json.dumps(
            {"release": True, "version": version, "runtime_abi": runtime_abi},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 沿用仓库默认 user_config.yaml（保留默认 webhook 与静态队列）
    ucfg_src = PROJECT_ROOT / "user_config.yaml"
    if ucfg_src.is_file():
        (stage_dir / "user_config.yaml").write_text(
            ucfg_src.read_text(encoding="utf-8"), encoding="utf-8"
        )

    # 生成简洁使用说明
    (stage_dir / "使用说明.txt").write_text(
        "DeltaForceMaa · 三角洲特勤处后台自动化便携版\n"
        "=================================================\n\n"
        "1. 无需安装 Python 或配置任何环境，解压到任意英文/中文路径后，双击 DeltaForceMaa.exe 即可启动。\n"
        "2. 首次使用请在界面中点击「启动云游戏外壳」，在弹出的浏览器中登录 START 云游戏。\n"
        "3. 登录完成后即可在主界面点击「启动无人值守循环」或「单次收菜并制造」。\n"
        "4. 若遇到仓库空间不足，程序将按安全方案 A 跳过满仓制造台并提醒人工清仓（绝不自动售卖物资）。\n"
        "5. 如部分老旧 Win10 系统提示缺少 WebView2，请从微软官网安装 Edge WebView2 Evergreen 运行时。\n",
        encoding="utf-8",
    )


def create_zip_archive(stage_dir: Path, zip_path: Path) -> None:
    print(f"[Build] 正在打包分发压缩包: {zip_path} ...")
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in stage_dir.rglob("*"):
            if file_path.is_file():
                arcname = Path(stage_dir.name) / file_path.relative_to(stage_dir)
                zf.write(file_path, arcname)
    print(f"[Build] 压缩包构建完成: {zip_path} ({_human_size(zip_path.stat().st_size)})")


def create_app_update_archive(stage_dir: Path, update_zip_path: Path) -> None:
    """构建仅包含程序代码/Pipeline/图标/配置模板的轻量热更包（不含 runtime/ 与 OCR 模型，约 1-2 MB）。"""
    print(f"[Build] 正在打包轻量增量热更包: {update_zip_path} ...")
    if update_zip_path.exists():
        update_zip_path.unlink()

    excluded_prefixes = (
        "runtime/",
        "resource/model/",
        "cloud-shell/cache/",
        "cloud-shell/debug/",
        "captures/",
        "debug/",
    )
    excluded_files = {
        "cloud-shell/maaend-cloud.exe",
        "user_config.yaml",
        "config/gui_settings.json",
        "config/profit_exclude.json",
        "config/bench_state.json",
        "config/stash_alert.json",
        "config/profit_plan.json",
    }

    count = 0
    with zipfile.ZipFile(update_zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(stage_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(stage_dir).as_posix()
            rel_lower = rel.lower()
            if rel_lower in excluded_files or any(rel_lower.startswith(p) for p in excluded_prefixes):
                continue
            zf.write(file_path, rel)
            count += 1
    print(
        f"[Build] 轻量热更包构建完成: {update_zip_path} "
        f"({count} 个文件, {_human_size(update_zip_path.stat().st_size)})"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 DeltaForceMaa Windows 免依赖便携发布包（方案一：嵌入式 Python）")
    parser.add_argument("--version", default="1.0.0", help="发布版本号 (默认: 1.0.0)")
    default_index = "https://pypi.org/simple" if os.environ.get("GITHUB_ACTIONS") else PYPI_MIRROR
    parser.add_argument("--index-url", default=default_index, help="PyPI 镜像源")
    parser.add_argument("--no-zip", action="store_true", help="仅生成便携文件夹，不压缩 .zip")
    args = parser.parse_args()

    stage_name = f"DeltaForceMaa-v{args.version}-win64-portable"
    stage_dir = RELEASE_DIR / stage_name
    zip_path = RELEASE_DIR / f"{stage_name}.zip"
    app_update_zip = RELEASE_DIR / f"DeltaForceMaa-v{args.version}-app-update.zip"

    if stage_dir.exists():
        print(f"[Build] 清理旧构建目录: {stage_dir}")
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    embed_zip = download_embed_python()
    runtime_dir = setup_embedded_runtime(stage_dir, embed_zip, args.index_url)
    prune_runtime(runtime_dir)
    copy_project_files(stage_dir, args.version)
    compile_native_launcher(stage_dir)

    total_size = _dir_size(stage_dir)
    print(f"[Build] 便携版目录就绪: {stage_dir} (解压总大小: {_human_size(total_size)})")

    if not args.no_zip:
        create_zip_archive(stage_dir, zip_path)
        create_app_update_archive(stage_dir, app_update_zip)

    return 0


if __name__ == "__main__":
    sys.exit(main())
