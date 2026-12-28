"""拾零（Shiling）启动入口

支持源码运行（python main.py）与 PyInstaller 打包后的 Shiling.exe 直接双击运行。
"""

import asyncio
import os
import shutil
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

# 确保源码态下 src 可导入
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).parent))


def _seed_bundled_defaults(bundle_dir: Path, base_dir: Path) -> None:
    """打包态首次运行时，将内置默认 prompts 和 skills 复制到 exe 同级目录，便于用户查看与自定义。"""
    if bundle_dir == base_dir:
        return

    for folder_name in ("prompts", "skills"):
        src_dir = bundle_dir / folder_name
        dst_dir = base_dir / folder_name
        if not src_dir.exists():
            continue
        dst_dir.mkdir(parents=True, exist_ok=True)
        for item in src_dir.iterdir():
            target = dst_dir / item.name
            if target.exists():
                continue
            try:
                if item.is_dir():
                    shutil.copytree(item, target)
                else:
                    shutil.copy2(item, target)
            except Exception as exc:
                print(f"[warn] 初始化默认资源 {folder_name}/{item.name} 失败: {exc}")


def _pick_available_port(host: str, preferred_port: int, max_tries: int = 20) -> int:
    """优先使用配置端口；若被占用则顺延寻找空闲端口。"""
    bind_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    for offset in range(max_tries):
        port = preferred_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((bind_host, port))
                return port
            except OSError:
                continue
    return preferred_port


def _open_browser_later(url: str, delay_sec: float = 1.3) -> None:
    """服务就绪后自动拉起系统默认浏览器。"""
    def _worker():
        time.sleep(delay_sec)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def main():
    from src.config import (
        BASE_DIR,
        BUNDLE_DIR,
        CONVERSATIONS_DIR,
        DATA_DIR,
        IS_FROZEN,
        LIBRARY_DIR,
        PROMPTS_DIR,
        WORKDIR,
        WORKSPACE_DIR,
        get_config,
    )

    # 创建必要目录
    for d in [DATA_DIR, WORKDIR, LIBRARY_DIR, PROMPTS_DIR, WORKSPACE_DIR, CONVERSATIONS_DIR]:
        d.mkdir(parents=True, exist_ok=True)

    # 打包态首次启动初始化默认提示词和内置技能
    if IS_FROZEN:
        _seed_bundled_defaults(BUNDLE_DIR, BASE_DIR)

    # 初始化数据库
    from src.database import init_db
    asyncio.run(init_db())

    # 启动 Web 服务
    config = get_config()
    import uvicorn
    from src.app import create_app

    app = create_app()
    port = _pick_available_port(config.host, int(config.port))
    display_host = "127.0.0.1" if config.host in ("0.0.0.0", "::", "") else config.host
    url = f"http://{display_host}:{port}"

    print("=" * 52)
    print("  >_ 拾零 · Shiling v0.4.0")
    print(f"  访问地址: {url}")
    print(f"  数据目录: {BASE_DIR}")
    if port != int(config.port):
        print(f"  提示: 端口 {config.port} 已被占用，已自动切换至 {port}")
    print("  页面入口: / (助手) | /submit (拾取) | /library (知识库) | /settings (设置)")
    print("  按 Ctrl+C 或直接关闭本窗口即可停止服务")
    print("=" * 52)

    no_browser = ("--no-browser" in sys.argv) or (os.environ.get("SHILING_NO_BROWSER", "").strip() == "1")
    if IS_FROZEN and not no_browser:
        _open_browser_later(url)

    uvicorn.run(app, host=config.host, port=port, log_level="info")


if __name__ == "__main__":
    main()
