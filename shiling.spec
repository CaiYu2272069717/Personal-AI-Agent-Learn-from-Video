# -*- mode: python ; coding: utf-8 -*-
"""拾零（Shiling）PyInstaller 打包配置

支持两种模式（通过环境变量 SHILING_BUILD_MODE 控制）：
- onedir（默认，推荐）：输出 dist/Shiling/Shiling.exe，启动快、误报少，适合打成便携 ZIP 发布
- onefile：输出单文件 dist/Shiling.exe
"""

import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve()
BUILD_MODE = os.environ.get("SHILING_BUILD_MODE", "onedir").strip().lower()
ICON_PATH = ROOT / "scripts" / "shiling.ico"

# 仅打包运行必需的只读资源与默认模板，绝不包含 config.local.json / data / library / workspace
datas = []
for folder in ("templates", "static", "prompts", "skills"):
    p = ROOT / folder
    if p.exists():
        datas.append((str(p), folder))

binaries = []
hiddenimports = [
    # Uvicorn / Starlette / FastAPI 动态加载模块
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "sse_starlette",
    "sse_starlette.sse",
    "aiosqlite",
    "multipart",
    "python_multipart",
    # tiktoken 编码注册表
    "tiktoken_ext",
    "tiktoken_ext.openai_public",
]

# 收集含原生扩展或数据文件的关键依赖
for pkg in ("sqlite_vec", "tiktoken", "trafilatura", "certifi"):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_bins
        hiddenimports += pkg_hidden
    except Exception:
        pass

# 收集项目内 src 所有子模块，避免动态导入遗漏
hiddenimports += collect_submodules("src")

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "_pytest",
        "tkinter",
        "matplotlib",
        "notebook",
        "IPython",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe_kwargs = dict(
    name="Shiling",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # 关闭 UPX 减少 Windows Defender 误报
    console=True,
    disable_windowed_traceback=False,
    icon=str(ICON_PATH) if ICON_PATH.exists() else None,
)

if BUILD_MODE == "onefile":
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        runtime_tmpdir=None,
        **exe_kwargs,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        **exe_kwargs,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name="Shiling",
    )
